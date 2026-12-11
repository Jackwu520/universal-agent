"""可插拔的音乐 provider。定义包（seam.py）不 import 这里。"""

from universal_agent.extensions.worlds.music.providers.fake import FakeMusicProvider
from universal_agent.extensions.worlds.music.providers.kugou import KuGouProvider

__all__ = ["FakeMusicProvider", "KuGouProvider"]
