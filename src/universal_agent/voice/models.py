"""语音模型探测：只做文件系统探测，不加载任何推理引擎。

`resolve_models()` 是纯函数式的：输入 `Settings`，输出模型文件路径与缺失清单。
它**不抛异常**（缺目录 / 缺文件都记进 ``missing``），也不 import sherpa_onnx——
`/voice/status` 靠它回答"能不能用"，把引擎加载延迟到第一次 WS 连接或第一次合成。

模型目录约定（与 sherpa-onnx 官方发布包一致）：

    <model_dir>/
      sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23/
        encoder-epoch-99-avg-1.int8.onnx / decoder-...int8.onnx / joiner-...int8.onnx / tokens.txt
      vits-icefall-zh-aishell3/
        model.onnx / lexicon.txt / tokens.txt / phone.fst / date.fst / number.fst /
        new_heteronym.fst / speakers.txt
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from universal_agent.config.settings import Settings

# 识别采样率是接口契约的一部分（客户端按 16kHz 单声道 s16le 推流）。
ASR_SAMPLE_RATE = 16000
ASR_DIR_PREFIX = "sherpa-onnx-streaming-zipformer-zh"
TTS_DIR_NAME = "vits-icefall-zh-aishell3"
ASR_ENCODER = "encoder-epoch-99-avg-1.int8.onnx"
ASR_DECODER = "decoder-epoch-99-avg-1.int8.onnx"
ASR_JOINER = "joiner-epoch-99-avg-1.int8.onnx"
ASR_TOKENS = "tokens.txt"
TTS_MODEL = "model.onnx"
TTS_LEXICON = "lexicon.txt"
TTS_TOKENS = "tokens.txt"
TTS_SPEAKERS = "speakers.txt"
TTS_RULE_FSTS: tuple[str, ...] = ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst")
# 相对数据目录 / 仓库根的默认模型位置：<data_dir>/models/voice、<repo>/data/models/voice。
DEFAULT_MODEL_SUBPATH: tuple[str, ...] = ("models", "voice")


@dataclass(frozen=True)
class VoiceModels:
    """一次模型探测的结果快照。路径字段为 None 表示该项未找到（见 ``missing``）。"""

    model_dir: Path
    asr_dir: Path | None = None
    encoder: Path | None = None
    decoder: Path | None = None
    joiner: Path | None = None
    asr_tokens: Path | None = None
    tts_dir: Path | None = None
    tts_model: Path | None = None
    tts_lexicon: Path | None = None
    tts_tokens: Path | None = None
    rule_fsts: tuple[Path, ...] = ()
    speaker_count: int | None = None
    missing: tuple[str, ...] = ()

    @property
    def asr_ready(self) -> bool:
        return all(
            path is not None for path in (self.encoder, self.decoder, self.joiner, self.asr_tokens)
        )

    @property
    def tts_ready(self) -> bool:
        return (
            self.tts_model is not None
            and self.tts_lexicon is not None
            and self.tts_tokens is not None
            and len(self.rule_fsts) == len(TTS_RULE_FSTS)
        )


def resolve_models(settings: Settings) -> VoiceModels:
    """定位语音模型文件；缺失项写入 ``missing``，不抛异常、不加载引擎。"""
    root, root_exists = _locate_model_root(settings)
    missing: list[str] = []
    if not root_exists:
        missing.append(str(root))
        return VoiceModels(model_dir=root, missing=tuple(missing))

    asr_dir = _locate_asr_dir(settings, root, missing)
    encoder = _required_file(asr_dir, ASR_ENCODER, missing)
    decoder = _required_file(asr_dir, ASR_DECODER, missing)
    joiner = _required_file(asr_dir, ASR_JOINER, missing)
    asr_tokens = _required_file(asr_dir, ASR_TOKENS, missing)

    tts_dir = _locate_tts_dir(settings, root, missing)
    tts_model = _required_file(tts_dir, TTS_MODEL, missing)
    tts_lexicon = _required_file(tts_dir, TTS_LEXICON, missing)
    tts_tokens = _required_file(tts_dir, TTS_TOKENS, missing)
    rule_fsts: list[Path] = []
    if tts_dir is not None:
        for name in TTS_RULE_FSTS:
            candidate = tts_dir / name
            if candidate.is_file():
                rule_fsts.append(candidate)
            else:
                missing.append(str(candidate))
    speaker_count = _speaker_count(tts_dir)

    return VoiceModels(
        model_dir=root,
        asr_dir=asr_dir,
        encoder=encoder,
        decoder=decoder,
        joiner=joiner,
        asr_tokens=asr_tokens,
        tts_dir=tts_dir,
        tts_model=tts_model,
        tts_lexicon=tts_lexicon,
        tts_tokens=tts_tokens,
        rule_fsts=tuple(rule_fsts),
        speaker_count=speaker_count,
        missing=tuple(missing),
    )


def _repo_root() -> Path:
    # 本文件在 <repo>/src/universal_agent/voice/models.py：parents[3] 才是仓库根。
    return Path(__file__).resolve().parents[3]


def _resolve(base: Path, raw: str) -> Path:
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _locate_model_root(settings: Settings) -> tuple[Path, bool]:
    """模型根目录：显式配置优先；否则依次探测 data_dir / 仓库 data 下的 models/voice。"""
    configured = settings.voice_model_dir.strip()
    if configured:
        root = _resolve(settings.workspace, configured)
        return root, root.is_dir()
    candidates = [
        settings.data_dir.joinpath(*DEFAULT_MODEL_SUBPATH),
        _repo_root().joinpath("data", *DEFAULT_MODEL_SUBPATH),
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate, True
    return candidates[0], False


def _locate_asr_dir(settings: Settings, root: Path, missing: list[str]) -> Path | None:
    configured = settings.voice_asr_dir.strip()
    if configured:
        candidate = _resolve(settings.workspace, configured)
        if candidate.is_dir():
            return candidate
        missing.append(str(candidate))
        return None
    try:
        children = sorted(path for path in root.iterdir() if path.is_dir())
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(ASR_DIR_PREFIX):
            return child
    missing.append(str(root / f"{ASR_DIR_PREFIX}*"))
    return None


def _locate_tts_dir(settings: Settings, root: Path, missing: list[str]) -> Path | None:
    configured = settings.voice_tts_dir.strip()
    candidate = _resolve(settings.workspace, configured) if configured else (root / TTS_DIR_NAME)
    if candidate.is_dir():
        return candidate
    missing.append(str(candidate))
    return None


def _required_file(directory: Path | None, name: str, missing: list[str]) -> Path | None:
    if directory is None:
        return None
    candidate = directory / name
    if candidate.is_file():
        return candidate
    missing.append(str(candidate))
    return None


def _speaker_count(tts_dir: Path | None) -> int | None:
    if tts_dir is None:
        return None
    speakers = tts_dir / TTS_SPEAKERS
    if not speakers.is_file():
        return None
    try:
        lines = speakers.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    count = sum(1 for line in lines if line.strip())
    return count or None


__all__ = [
    "ASR_DECODER",
    "ASR_DIR_PREFIX",
    "ASR_ENCODER",
    "ASR_JOINER",
    "ASR_SAMPLE_RATE",
    "ASR_TOKENS",
    "TTS_DIR_NAME",
    "TTS_LEXICON",
    "TTS_MODEL",
    "TTS_RULE_FSTS",
    "TTS_SPEAKERS",
    "TTS_TOKENS",
    "VoiceModels",
    "resolve_models",
]
