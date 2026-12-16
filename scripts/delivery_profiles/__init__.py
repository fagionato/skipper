"""Perfis de entrega do Skipper (v1: `standard` e `android_candidate`)."""

from __future__ import annotations

from .android_candidate import AndroidCandidateProfile
from .base import DeliveryProfile, capture_result, make_result
from .standard import StandardProfile

PROFILE_CLASSES = {
    "standard": StandardProfile,
    "android_candidate": AndroidCandidateProfile,
}


class ProfileError(ValueError):
    """Perfil de entrega desconhecido ou plataforma sem mapeamento no adaptador."""


def get_profile(name: str, key: str = "delivery.by_platform"):
    profile_cls = PROFILE_CLASSES.get(name)
    if profile_cls is None:
        raise ProfileError(
            f"perfil de entrega desconhecido em {key}: {name!r} "
            f"(esperado: {', '.join(PROFILE_CLASSES)})"
        )
    return profile_cls()


def resolve_profile(
    config: dict, unit: dict | None = None, *, platform: str | None = None
) -> DeliveryProfile:
    """Escolhe o perfil pelo gravado no `open` ou por `delivery.by_platform`/compatibilidade.

    `platform` deve vir normalizada pelo núcleo (ex.: `"Android"` -> `"android"`). Sem o
    argumento, tenta normalizar `unit["platform"]`; valores não-texto de `delivery_profile`
    falham fechado.
    """
    unit = unit or {}
    recorded = unit.get("delivery_profile")
    if recorded is not None:
        if not isinstance(recorded, str):
            raise ProfileError(
                "queue[].delivery_profile deve ser texto com o nome do perfil de entrega; "
                f"recebido {type(recorded).__name__}"
            )
        name = recorded.strip()
        if name:
            return get_profile(name, "queue[].delivery_profile")
    if platform is None:
        raw = unit.get("platform", "")
        try:
            from sk_queue_stories import PlatformError, normalize_platform

            platform = normalize_platform(raw, str(unit.get("id", "")))
        except (ImportError, PlatformError):
            platform = str(raw or "").strip()
    platform = str(platform or "").strip()
    delivery = config.get("delivery") or {}
    mapping = delivery.get("by_platform") or {}
    # Unidade aberta antes da S5a (sem perfil gravado) cai no padrão de compatibilidade;
    # só uma unidade nova no `open` usa o mapeamento configurado no adaptador.
    legacy_opened = bool(unit.get("worktree") or unit.get("branch"))
    if mapping and not legacy_opened:
        if platform in mapping:
            key = f"delivery.by_platform.{platform}"
            name = mapping[platform]
        elif "" in mapping:
            key = "delivery.by_platform['']"
            name = mapping[""]
        else:
            raise ProfileError(
                f"plataforma {platform!r} sem perfil em delivery.by_platform "
                f"(chave delivery.by_platform.{platform} ausente)"
            )
        return get_profile(name, key)
    name = "android_candidate" if platform == "android" else "standard"
    return get_profile(name, "delivery.by_platform")


__all__ = [
    "AndroidCandidateProfile",
    "DeliveryProfile",
    "PROFILE_CLASSES",
    "ProfileError",
    "StandardProfile",
    "capture_result",
    "get_profile",
    "make_result",
    "resolve_profile",
]
