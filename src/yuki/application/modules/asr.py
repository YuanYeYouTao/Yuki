"""Build incoming ASR from its explicit protocol and complete connection."""

import httpx

from yuki.application.lifecycle import LifecycleRegistry
from yuki.asr.provider import HTTPASRProvider
from yuki.asr.service import ASRService
from yuki.config import Settings
from yuki.media.resolver import MediaResolver
from yuki.model_runtime.connections import ASRConnection
from yuki.settings_domains import ASRSettings


class ConnectedASRService(ASRService):
    """Keep one admission queue and HTTP pool across complete connection changes."""

    def __init__(self, settings: Settings, connection: ASRConnection | None, api_key: str) -> None:
        self._source = settings
        self._connection = connection
        self._api_key = api_key
        self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
        initial, provider = self._select()
        super().__init__(
            settings=initial,
            provider=provider,
            resolver=MediaResolver(
                max_download_bytes=initial.asr_max_download_bytes,
                timeout_seconds=min(20, initial.asr_timeout_seconds),
            ),
        )
        self._unsubscribe = settings.on_change(tuple(ASRSettings.model_fields), self._refresh)

    def _select(self) -> tuple[ASRSettings, HTTPASRProvider | None]:
        current = self._source.asr
        connection = self._connection
        if connection is None:
            base_url, key = self._source.asr_credentials
        else:
            base_url, key = connection.base_url, self._api_key
            current = current.model_copy(
                update={
                    "asr_enabled": connection.enabled,
                    "asr_base_url": base_url,
                    "asr_api_key": key,
                    "asr_model": connection.model,
                    "asr_protocol": connection.protocol,
                }
            )
            if connection.api_key_env and not key:
                return current, None
        if not current.asr_enabled or not base_url:
            return current, None
        return current, HTTPASRProvider(
            base_url=base_url,
            api_key=key,
            model=current.asr_model,
            protocol=current.asr_protocol,
            timeout_seconds=current.asr_timeout_seconds,
            client=self._client,
        )

    def _refresh(self) -> None:
        self.activate(*self._select())

    def activate_connection(self, connection: ASRConnection | None, api_key: str) -> None:
        self._connection, self._api_key = connection, api_key
        self._refresh()

    async def close(self) -> None:
        self._unsubscribe()
        try:
            await super().close()
        finally:
            await self._client.aclose()


def build_asr(
    settings: Settings,
    lifecycle: LifecycleRegistry,
    *,
    connection: ASRConnection | None = None,
    api_key: str = "",
) -> ConnectedASRService:
    service = ConnectedASRService(settings, connection, api_key)
    lifecycle.register("asr", close=service.close)
    return service
