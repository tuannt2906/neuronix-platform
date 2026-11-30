import pytest

from neuronix.core.errors import AuthenticationError
from neuronix.security.api_keys import (
    extract_bearer,
    generate_api_key,
    hash_key,
    parse_api_key,
    verify_key,
)
from neuronix.security.domain import (
    ALL_SCOPES,
    Action,
    Binding,
    Principal,
    Role,
    is_allowed,
)

PEPPER = "p" * 32


def test_key_format_and_round_trip() -> None:
    key = generate_api_key("production", PEPPER)
    assert key.full_key.startswith("nx_prod_")
    parsed = parse_api_key(key.full_key)
    assert parsed.prefix == key.prefix
    assert len(key.key_hmac) == 32
    assert verify_key(PEPPER, key.full_key, key.key_hmac)


def test_keys_are_unique_and_secret_is_256_bits() -> None:
    a, b = generate_api_key("test", PEPPER), generate_api_key("test", PEPPER)
    assert a.full_key != b.full_key
    assert len(a.full_key.rsplit("_", 1)[1]) == 64


def test_verification_depends_on_the_pepper_and_exact_key() -> None:
    key = generate_api_key("test", PEPPER)
    assert not verify_key("x" * 32, key.full_key, key.key_hmac)
    assert not verify_key(PEPPER, key.full_key + "0", key.key_hmac)
    assert hash_key(PEPPER, key.full_key) == key.key_hmac  # deterministic


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "nx",
        "nx_dev_short_secret",
        "sk_dev_" + "a" * 10 + "_" + "b" * 64,
        "nx_dev_" + "z" * 10 + "_" + "b" * 64,  # non-hex prefix
        "nx_dev_" + "a" * 10 + "_" + "g" * 64,  # non-hex secret
        "nx_dev_" + "a" * 10 + "_" + "b" * 63,
        "nx_dev_" + "a" * 10 + "_" + "b" * 64 + "_extra",
    ],
)
def test_malformed_keys_are_plain_authentication_failures(raw: str) -> None:
    with pytest.raises(AuthenticationError):
        parse_api_key(raw)


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer   "])
def test_bad_authorization_headers(header: str | None) -> None:
    with pytest.raises(AuthenticationError):
        extract_bearer(header)


def test_bearer_extraction_is_case_insensitive() -> None:
    assert extract_bearer("bearer  tok ") == "tok"


def principal(*bindings: Binding, project: str = "prj_a", scopes=ALL_SCOPES) -> Principal:  # type: ignore[no-untyped-def]
    return Principal(
        id="prn_1",
        name="t",
        kind="user",
        project_id=project,
        bindings=frozenset(bindings),
        scopes=frozenset(scopes),
    )


RBAC_MATRIX = [
    # role, action, expected on own project
    (Role.VIEWER, Action.MODEL_READ, True),
    (Role.VIEWER, Action.MODEL_WRITE, False),
    (Role.VIEWER, Action.DEPLOYMENT_WRITE, False),
    (Role.VIEWER, Action.INFERENCE_INVOKE, False),
    (Role.DEVELOPER, Action.MODEL_WRITE, True),
    (Role.DEVELOPER, Action.DEPLOYMENT_WRITE, True),
    (Role.DEVELOPER, Action.MODEL_DELETE, False),
    (Role.DEVELOPER, Action.KEY_MANAGE, False),
    (Role.PROJECT_ADMIN, Action.MODEL_DELETE, True),
    (Role.PROJECT_ADMIN, Action.KEY_MANAGE, True),
    (Role.PROJECT_ADMIN, Action.AUDIT_READ, False),
    (Role.INFERENCE, Action.INFERENCE_INVOKE, True),
    (Role.INFERENCE, Action.MODEL_READ, True),
    (Role.INFERENCE, Action.MODEL_WRITE, False),
    (Role.INFERENCE, Action.DEPLOYMENT_READ, False),
]


@pytest.mark.parametrize(("role", "action", "expected"), RBAC_MATRIX)
def test_project_role_matrix(role: Role, action: Action, expected: bool) -> None:
    p = principal(Binding("prj_a", role))
    assert is_allowed(p, action, "prj_a") is expected


@pytest.mark.parametrize("role", [r for r in Role if r is not Role.PLATFORM_ADMIN])
def test_project_roles_never_cross_projects(role: Role) -> None:
    p = principal(Binding("prj_a", role))
    assert all(not is_allowed(p, a, "prj_b") for a in Action)


def test_platform_admin_can_do_everything_everywhere() -> None:
    p = principal(Binding(None, Role.PLATFORM_ADMIN))
    assert p.is_platform_admin
    assert all(is_allowed(p, a, "prj_b") for a in Action)
    assert is_allowed(p, Action.AUDIT_READ, None)


def test_platform_level_resources_need_a_platform_wide_binding() -> None:
    assert not is_allowed(principal(Binding("prj_a", Role.PROJECT_ADMIN)), Action.AUDIT_READ, None)


def test_key_scopes_restrict_what_a_principal_may_do() -> None:
    admin = Binding(None, Role.PLATFORM_ADMIN)
    inference_only = principal(admin, scopes={"inference"})
    management_only = principal(admin, scopes={"management"})
    assert is_allowed(inference_only, Action.INFERENCE_INVOKE, "prj_a")
    assert not is_allowed(inference_only, Action.MODEL_WRITE, "prj_a")
    assert is_allowed(management_only, Action.MODEL_WRITE, "prj_a")
    assert not is_allowed(management_only, Action.INFERENCE_INVOKE, "prj_a")


def test_a_principal_without_bindings_can_do_nothing() -> None:
    assert not any(is_allowed(principal(), a, "prj_a") for a in Action)
