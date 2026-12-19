"""Challenge services package."""

from flaresolverr.services.altcha import AltchaService
from flaresolverr.services.base import ChallengeService
from flaresolverr.services.brave import BraveService
from flaresolverr.services.careerjet import CareerjetService
from flaresolverr.services.cloudflare import CloudflareService
from flaresolverr.services.ddos_guard import DDoSGuardService
from flaresolverr.services.fcaptcha import FCaptchaService
from flaresolverr.services.manager import ServiceManager
from flaresolverr.services.powblock import PowBlockService
from flaresolverr.services.privatecaptcha import PrivateCaptchaService

__all__ = [
    "SERVICE_MANAGER",
    "AltchaService",
    "BraveService",
    "CareerjetService",
    "ChallengeService",
    "CloudflareService",
    "DDoSGuardService",
    "FCaptchaService",
    "PowBlockService",
    "PrivateCaptchaService",
    "ServiceManager",
]

SERVICE_MANAGER = ServiceManager()
SERVICE_MANAGER.register(CloudflareService())
SERVICE_MANAGER.register(DDoSGuardService())
SERVICE_MANAGER.register(PowBlockService())
SERVICE_MANAGER.register(BraveService())
SERVICE_MANAGER.register(FCaptchaService())
SERVICE_MANAGER.register(PrivateCaptchaService())
SERVICE_MANAGER.register(AltchaService())
SERVICE_MANAGER.register(CareerjetService())
