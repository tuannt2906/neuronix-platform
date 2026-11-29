"""Persistence infrastructure: engine, ORM mappings, unit of work, repositories, migrations.

Holds no business rules. Repository *interfaces* are declared by the modules that own them
(for example ``workers.ports.JobRepository``); this package provides the SQL implementations.
"""
