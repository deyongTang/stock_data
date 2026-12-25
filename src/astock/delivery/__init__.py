"""生产级盘后投研底稿自动投递模块（Google Drive 桌面目录同步 + 标准 SMTP 邮件分发）。"""

from .prod_delivery import (
    DeliveryError,
    build_release_email_message,
    default_delivery_state_path,
    load_delivery_config,
    load_verified_latest_release,
    send_release_email,
    sync_release_to_gdrive_dir,
)

__all__ = [
    "DeliveryError",
    "build_release_email_message",
    "default_delivery_state_path",
    "load_delivery_config",
    "load_verified_latest_release",
    "send_release_email",
    "sync_release_to_gdrive_dir",
]
