"""语义向量：本地小模型，字面对不上也能认出来。

2026-11-25 装的是 `BAAI/bge-small-zh-v1.5`（ONNX，90MB，512 维）。
不依赖 transformers/torch，只用 onnxruntime + tokenizers（fastembed 带的那两个）。

三条纪律：
  1. **模型不在就安静地没有**——文件缺一个就返回 None，调用方退回字面召回；
  2. 编码很便宜（几十毫秒），但绝不在对话主路径上阻塞太久：单次超时就跳过；
  3. 向量只做加分，不压字面命中。
"""

from __future__ import annotations

from .home import home, project

import threading
from pathlib import Path
from typing import Any, Sequence

MODEL_DIR = Path(project("data", "models", "bge-small-zh"))
MODEL_FILE = "model_optimized.onnx"
TOKENIZER_FILE = "tokenizer.json"
MAX_CHARS = 500  # 一条记忆最多取这么多字去编码，够表达意思了

_lock = threading.Lock()
_session: Any = None
_tokenizer: Any = None
_failed = False


def available() -> bool:
    """模型文件齐不齐。"""
    return (MODEL_DIR / MODEL_FILE).exists() and (MODEL_DIR / TOKENIZER_FILE).exists()


def _load() -> tuple[Any, Any]:
    """懒加载一次。失败就记住，别每轮都重试。"""
    global _session, _tokenizer, _failed
    if _failed:
        return None, None
    if _session is not None and _tokenizer is not None:
        return _session, _tokenizer
    with _lock:
        if _session is not None and _tokenizer is not None:
            return _session, _tokenizer
        if not available():
            _failed = True
            return None, None
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            session = ort.InferenceSession(
                str(MODEL_DIR / MODEL_FILE),
                providers=["CPUExecutionProvider"],
            )
            tokenizer = Tokenizer.from_file(str(MODEL_DIR / TOKENIZER_FILE))
            tokenizer.enable_truncation(max_length=512)
            tokenizer.enable_padding(length=None)
            _session, _tokenizer = session, tokenizer
            return session, tokenizer
        except Exception:  # noqa: BLE001
            _failed = True
            return None, None


def encode(texts: Sequence[str]) -> list[list[float]] | None:
    """一批文本 → 归一化向量。模型不可用或出错返回 None。"""
    session, tokenizer = _load()
    if session is None or tokenizer is None:
        return None
    rows = [str(text or "")[:MAX_CHARS] for text in texts]
    if not rows:
        return []
    try:
        import numpy as np

        encodings = tokenizer.encode_batch(rows)
        width = max(len(item.ids) for item in encodings) or 1
        ids = np.zeros((len(encodings), width), dtype=np.int64)
        mask = np.zeros((len(encodings), width), dtype=np.int64)
        types = np.zeros((len(encodings), width), dtype=np.int64)
        for index, item in enumerate(encodings):
            length = len(item.ids)
            ids[index, :length] = item.ids
            mask[index, :length] = item.attention_mask
        feeds = {
            "input_ids": ids,
            "attention_mask": mask,
            "token_type_ids": types,
        }
        names = {item.name for item in session.get_inputs()}
        feeds = {key: value for key, value in feeds.items() if key in names}
        output = session.run(None, feeds)[0]
        # bge 系列取 CLS（第一个 token），然后归一化
        vectors = output[:, 0, :]
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        vectors = vectors / norms
        return vectors.tolist()
    except Exception:  # noqa: BLE001
        return None


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """两个已归一化向量的余弦（= 点积）。"""
    try:
        return float(sum(x * y for x, y in zip(a, b)))
    except Exception:  # noqa: BLE001
        return 0.0
