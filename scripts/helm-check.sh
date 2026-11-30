#!/usr/bin/env bash
# Lint and render both charts with throwaway containers (no Helm install needed), then validate the
# rendered manifests with kubeconform. Needs Docker. Run it with `make helm-check`.
set -uo pipefail
cd "$(dirname "$0")/.."
H="${PWD}/deploy/helm"
HELM="docker run --rm -v $H:/charts alpine/helm:3.17.1"
KC="docker run --rm -i ghcr.io/yannh/kubeconform:v0.6.7 -strict -summary -ignore-missing-schemas -kubernetes-version 1.31.0"
fail=0

run() { # run "<title>" cmd...
  local title="$1"; shift
  echo "== $title"
  "$@" || { echo "FAILED: $title"; fail=1; }
}

for values in values.yaml values-dev.yaml values-staging.yaml values-production.yaml; do
  run "lint neuronix ($values)" $HELM lint /charts/neuronix -f /charts/neuronix/$values
done
run "lint workload chart" $HELM lint /charts/neuronix-workload-cluster

# The values overlays need a database secret name etc.; defaults supply them. Render and validate.
for values in values-dev.yaml values-staging.yaml values-production.yaml; do
  echo "== render + kubeconform neuronix ($values)"
  $HELM template rel /charts/neuronix -n neuronix-system -f /charts/neuronix/$values | $KC || fail=1
done

echo "== render + kubeconform neuronix with every optional feature"
$HELM template rel /charts/neuronix -n neuronix-system -f /charts/neuronix/values-dev.yaml \
  --set edge.mode=gatewayApi --set edge.hosts.api=a.example --set edge.hosts.gateway=g.example \
  --set 'edge.gatewayApi.parentRefs[0].name=gw' --set 'edge.gatewayApi.parentRefs[0].namespace=gws' \
  --set networkPolicy.enabled=true --set networkPolicy.monitoringNamespace=monitoring \
  --set 'networkPolicy.allowFromNamespaces[0]=ingress' \
  --set monitoring.serviceMonitor.enabled=true --set gateway.autoscaling.enabled=true \
  --set registry.backend=mlflow --set registry.mlflowTrackingUri=http://mlflow:5000 \
  --set secrets.hubTokenKey=hf-token --set secrets.mlflowTokenKey=mlflow-token \
  --set 'clusters.credentials[0].profile=cluster-a' --set 'clusters.credentials[0].secretName=cluster-a-access' \
  --set 'clusters.credentials[0].key=kubeconfig' | $KC || fail=1

echo "== render + kubeconform workload chart (defaults and everything on)"
$HELM template rel /charts/neuronix-workload-cluster | $KC || fail=1
$HELM template rel /charts/neuronix-workload-cluster --set namespace.create=true \
  --set artifactReader.create=true --set artifactReader.accessKey=a --set artifactReader.secretKey=b \
  --set networkPolicy.enabled=true --set networkPolicy.monitoringNamespace=monitoring \
  --set 'networkPolicy.gateway.namespaceSelector.matchLabels.name=neuronix-system' \
  --set 'controller.subjects[0].kind=ServiceAccount' --set 'controller.subjects[0].name=neuronix-worker' \
  --set 'controller.subjects[0].namespace=neuronix-system' | $KC || fail=1

echo "== schema negative checks (these MUST fail)"
$HELM template rel /charts/neuronix --set edge.mode=bogus >/dev/null 2>&1 && { echo "edge.mode=bogus was accepted"; fail=1; }
$HELM template rel /charts/neuronix-workload-cluster --set namespace.name=Bad_Name >/dev/null 2>&1 && { echo "bad namespace was accepted"; fail=1; }
$HELM template rel /charts/neuronix-workload-cluster --set artifactReader.create=true >/dev/null 2>&1 && { echo "create without keys was accepted"; fail=1; }

echo "RESULT fail=$fail"
exit $fail
