"""相机像元尺寸表：按相机型号查像元边长（µm），未知型号由界面询问后写回。

文件格式（JSON，可手工编辑；键=型号，值=像元 µm）：

    {
      "ZYLA-5.5-USB3": 6.5,
      "pco.panda 4.2": 6.5
    }

- 型号来源：Andor 取 SDK 的 `CameraModel`（如 `ZYLA-5.5-USB3`）；
  PCO 取 description 的 `type`（如 `pco.panda 4.2`）。
- 匹配时忽略大小写、空格和标点，`ZYLA-5.5-USB3` 与 `zyla 5.5 usb3` 等价；
  一方是另一方前缀（≥5 字符）也算命中，便于 `ZYLA-5.5` 覆盖 `ZYLA-5.5-USB3`。
- 文件位置：环境变量 `ACQ_PIXEL_SIZE_FILE` → 否则本模块同目录的
  `pixel_sizes.json`；该目录不可写时，写回退到
  `%LOCALAPPDATA%\\acquisition_app\\pixel_sizes.json`。
- 文件里的条目覆盖下面的内置兜底值；文件损坏/缺项不会影响启动。
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

FILE_ENV = "ACQ_PIXEL_SIZE_FILE"
FILE_NAME = "pixel_sizes.json"

# 内置兜底：文件缺失或被删掉时仍能识别常见机型（文件优先，可覆盖）
DEFAULT_TABLE: dict[str, float] = {
    # Andor Zyla 系列（2560×2160 / 2048×2048）像元均为 6.5 µm
    "ZYLA-5.5-USB3": 6.5,
    "ZYLA-4.2-USB3": 6.5,
    "ZYLA-4.2PLUS-USB3": 6.5,
    "ZYLA-5.5-CL": 6.5,
    "ZYLA-4.2-CL": 6.5,
    "ZYLA-4.2PLUS-CL": 6.5,
    # PCO panda
    "pco.panda 4.2": 6.5,
    "pco.panda 26": 2.5,
}

_CACHE: dict[str, float] | None = None
MODEL_MIN_PREFIX = 5          # 前缀匹配至少这么多个字符，避免过短键误配
MIN_UM, MAX_UM = 0.01, 1000.0


def table_path() -> Path:
    """像元表文件路径（环境变量优先）。"""
    override = os.environ.get(FILE_ENV)
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / FILE_NAME


def _fallback_path() -> Path:
    base = (
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("XDG_CACHE_HOME")
        or str(Path.home())
    )
    return Path(base) / "acquisition_app" / FILE_NAME


def normalize(model: str) -> str:
    """型号归一化：只保留小写字母和数字，用于忽略大小写/空格/标点。"""
    return re.sub(r"[^0-9a-z]+", "", str(model or "").lower())


def _warn(message: str) -> None:
    """控制台编码不支持中文时（如 CI 的 cp1252）退化为可编码文本。"""
    try:
        print(message)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(message.encode(encoding, "replace").decode(encoding, "replace"))


def _read_file(path: Path) -> dict[str, float]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        _warn(f"警告：读取像元表失败（{path}）：{exc}")
        return {}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        _warn(f"警告：像元表格式错误（{path}）：{exc}，本次按空表处理")
        return {}
    if not isinstance(raw, dict):
        _warn(f"警告：像元表应为 {{型号: 像元µm}} 对象（{path}），已忽略")
        return {}
    table: dict[str, float] = {}
    for model, value in raw.items():
        try:
            um = float(value)
        except (TypeError, ValueError):
            _warn(f"警告：像元表 {model!r} 的值不是数字（{value!r}），已忽略")
            continue
        if not math.isfinite(um) or not MIN_UM <= um <= MAX_UM:
            _warn(f"警告：像元表 {model!r} 的值超出范围（{value!r}），已忽略")
            continue
        table[str(model)] = um
    return table


def _write(path: Path, table: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: table[key] for key in sorted(table, key=str.lower)}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".pixel_sizes.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(refresh: bool = False) -> dict[str, float]:
    """内置兜底 + 文件（文件优先）；结果按进程缓存。"""
    global _CACHE
    if _CACHE is not None and not refresh:
        return dict(_CACHE)
    table = dict(DEFAULT_TABLE)
    table.update(_read_file(table_path()))
    _CACHE = table
    return dict(table)


def lookup(model: str) -> tuple[float, str] | None:
    """按型号查像元（µm），返回 ``(像元, 命中的键)``；查不到返回 ``None``。"""
    key = normalize(model)
    if not key:
        return None
    index: dict[str, tuple[str, float]] = {}
    for name, um in load().items():
        norm = normalize(name)
        if norm:
            index[norm] = (name, um)
    if key in index:
        name, um = index[key]
        return um, name
    matches = [
        (norm, name, um)
        for norm, (name, um) in index.items()
        if len(norm) >= MODEL_MIN_PREFIX
        and (norm.startswith(key) or key.startswith(norm))
    ]
    if matches:
        # 命中的多个型号若像元一致（例如 ZYLA-5.5 → USB3 / CL 都是 6.5），
        # 可以直接采用；像元不一致就不猜，交给界面询问。
        values = {round(item[2], 6) for item in matches}
        if len(values) == 1:
            return matches[0][2], matches[0][1]
    return None


def remember(model: str, um: float) -> Path:
    """把 ``型号→像元`` 写入表文件（保留已有条目），返回实际写入路径。"""
    model = str(model or "").strip()
    um = float(um)
    if not model:
        raise ValueError("型号为空，无法记录像元大小")
    if not math.isfinite(um) or not MIN_UM <= um <= MAX_UM:
        raise ValueError(f"像元大小超出范围（{MIN_UM}–{MAX_UM} µm）: {um}")

    global _CACHE
    primary = table_path()
    table = _read_file(primary)
    table[model] = um

    errors: list[str] = []
    fallback = _fallback_path()
    for candidate in (primary, fallback if fallback != primary else None):
        if candidate is None:
            continue
        try:
            _write(candidate, table)
        except OSError as exc:
            errors.append(f"{candidate}（{exc}）")
            continue
        _CACHE = None
        return candidate
    raise OSError("像元表写入失败：" + "；".join(errors))
