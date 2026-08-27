"""HTTP transports over the transport-agnostic application service."""

from nrcopilot.api.service import CopilotService, ServiceError, get_service, reset_service

__all__ = ["CopilotService", "ServiceError", "get_service", "reset_service"]
