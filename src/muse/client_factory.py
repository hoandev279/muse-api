"""Create the configured video client without starting external resources eagerly."""

from __future__ import annotations

from muse.accounts import AccountPool
from muse.client import MockBehavior, MockClient, VideoClient
from muse.config import Config
from muse.muse_client import CloakMuseClient
from muse.session_store import Session

FAILURE_CAPTURE_DIRNAME = "errors"


def create_video_client(config: Config) -> VideoClient:
    if config.client.mode == "demo":
        return MockClient(MockBehavior(submit_delay=0.25, poll_delay=0.3, polls_until_done=2))
    # Real mode is always invisible. Browser mode respects the debug switch.
    return cloak_client(
        config, headless=True if config.client.mode == "real" else config.client.headless
    )


def cloak_client(config: Config, *, headless: bool) -> CloakMuseClient:
    return CloakMuseClient(
        base_url=config.base_url,
        timeout=config.network.timeout,
        proxy=config.network.proxy,
        headless=headless,
        humanize=config.client.humanize,
        geoip=config.client.geoip,
        verify_tls=config.network.verify_tls,
        user_agent=config.network.user_agent,
        # Ảnh màn hình + câu trả lời cuối của Muse khi job hỏng sau lúc đã gửi yêu cầu.
        failure_capture_dir=config.output_dir / FAILURE_CAPTURE_DIRNAME,
        video_template=config.muse.video_template,
        image_template=config.muse.image_template,
        max_nudges=config.muse.max_nudges,
        reference_hint=config.muse.reference_hint,
        transport=config.muse.transport,
    )


def pool_for_run(
    config: Config,
    sessions: tuple[Session, ...],
    persistent_pool: AccountPool,
) -> AccountPool:
    """Demo runs use an isolated pool so they never consume persisted real quota."""
    if config.client.mode == "demo":
        return AccountPool(sessions, config.quota)
    return persistent_pool
