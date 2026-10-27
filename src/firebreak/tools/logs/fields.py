"""Sandbox log index and field names (otel mapping mode).

Dependency-free so pipelines/log_templates can import them in the slim Spark
container without the server stack.
"""

INDEX = "sandbox-logs-*"
SERVICE_FIELD = "resource.attributes.service.name"
BODY_FIELD = "body.text"
