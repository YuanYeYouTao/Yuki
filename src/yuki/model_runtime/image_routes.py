"""Which connections draw pictures: the operator's route, else a key that is already there."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from yuki.model_runtime.models import ModelProfile, ModelProtocol, ModelTask
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS, ImageDefaults, ProviderPreset

# Vendors keep a drawing request open for up to ten minutes; one given up on is still billed.
IMAGE_TIMEOUT_SECONDS = 600.0
_CUSTOM_GEMINI = ImageDefaults(
    adapter="gemini",
    max_references=14,
    aspect_field="aspectRatio",
    aspects=("1:1", "2:3", "3:2"),
)


@dataclass(frozen=True, slots=True)
class ImageConnection:
    profile: ModelProfile
    defaults: ImageDefaults
    base_url: str
    api_key: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ImageRoute:
    """Usable connections in order. Only a chain the operator wrote may move on to the next."""

    connections: tuple[ImageConnection, ...]
    # Keep the configured head even when only a later connection can handle the request.
    head_id: str | None

    @property
    def selection(self) -> dict[str, str | None]:
        """First available drawing connection, before any editing constraints."""
        return {
            "mode": "explicit" if self.head_id else "auto",
            "profile": self.connections[0].profile.id if self.connections else None,
        }


def _qwen_workspace(address: str) -> bool:
    url = urlsplit(address)
    return (url.hostname or "").endswith(".maas.aliyuncs.com") and url.path.rstrip(
        "/"
    ) == "/compatible-mode/v1"


def _vendor(profile: ModelProfile) -> ProviderPreset | None:
    """The address decides before the name: setup stores every vendor as a custom one."""
    address = profile.base_url.rstrip("/")
    if _qwen_workspace(address):
        return next(item for item in PROVIDER_PRESETS if item.provider == "qwen")
    return next(
        (item for item in PROVIDER_PRESETS if address and item.default_base_url == address), None
    ) or next(
        (item for item in PROVIDER_PRESETS if item.provider == profile.provider.casefold()), None
    )


def _connection(
    profile: ModelProfile, pool: ModelClientPool, *, routed: bool
) -> ImageConnection | None:
    if (
        profile.oauth_account
        or (not routed and not pool.api_key_for(profile))
        or not pool.configured(profile)
    ):
        return None  # OpenAI refuses pictures for a ChatGPT plan account.
    vendor = _vendor(profile)
    defaults = vendor.image_defaults if vendor is not None else None
    native = profile.protocol is ModelProtocol.GEMINI
    if native and not profile.base_url.rstrip("/").endswith("/v1beta"):
        defaults = None  # Vertex and v1 lack the fields and the model of Gemini's v1beta.
    if defaults is None or (defaults.adapter == "gemini") is not native:
        if not routed:
            return None
        # Another host the operator chose: only what every host of this protocol takes.
        defaults = _CUSTOM_GEMINI if native else ImageDefaults()
    base_url = profile.base_url
    if not routed:
        if not defaults.model:
            return None
        profile = profile.model_copy(
            update={"model": defaults.model, "timeout_seconds": IMAGE_TIMEOUT_SECONDS}
        )
    return ImageConnection(profile, defaults, base_url.rstrip("/") + "/", pool.api_key_for(profile))


def _auxiliary_profiles(catalog: ModelProfileCatalog) -> list[ModelProfile]:
    """An enabled non-chat key can also draw, only at its own vendor's address."""
    profiles = []
    for name, connection in (
        ("vision", catalog.vision),
        ("embedding", catalog.embedding),
        ("asr", catalog.asr),
    ):
        if connection is None or not connection.enabled or not connection.api_key_env:
            continue
        address = connection.base_url.rstrip("/")
        for vendor in PROVIDER_PRESETS:
            drawing = vendor.image_defaults
            if not drawing or not drawing.model or not address:
                continue
            embedding = vendor.embedding_defaults
            workspace = vendor.provider == "qwen" and _qwen_workspace(address)
            if (
                not workspace
                and address != vendor.default_base_url
                and not (
                    name == "embedding"
                    and embedding
                    and address == embedding.base_url
                    and urlsplit(address).netloc == urlsplit(vendor.default_base_url).netloc
                )
            ):
                continue
            profiles.append(
                ModelProfile(
                    id=f"image.{name}",
                    provider=vendor.provider,
                    protocol=ModelProtocol(vendor.protocol),
                    base_url=address if workspace else vendor.default_base_url,
                    api_key_env=connection.api_key_env,
                    model=drawing.model,
                    timeout_seconds=IMAGE_TIMEOUT_SECONDS,
                    max_retries=0,
                    default_temperature=0,
                    default_max_output_tokens=1,
                )
            )
            break
    return profiles


def image_route(catalog: ModelProfileCatalog, pool: ModelClientPool) -> ImageRoute:
    route = catalog.routes.get(ModelTask.IMAGE_GENERATION)
    if route is not None:
        profiles = [catalog.profiles[identity] for identity in route.chain]
    else:
        main = catalog.routes[ModelTask.CHAT_AGENT].profile_id
        profiles = sorted(
            (profile for profile in catalog.profiles.values() if profile.image_auto),
            key=lambda profile: profile.id != main,
        )
        profiles.extend(_auxiliary_profiles(catalog))
    found = (_connection(profile, pool, routed=route is not None) for profile in profiles)
    return ImageRoute(
        tuple(item for item in found if item is not None), route.profile_id if route else None
    )
