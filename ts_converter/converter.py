"""繁简/简繁转换核心模块。

流程：
1. 在原始文本上扫描一对多歧义字，检查缓存
2. 对缓存未命中的批量请求 AI
3. 在字符级别应用转换（AI 结果 + 一对一查表）
"""
import logging
import threading
from typing import Optional

from ts_converter.ai_client import AIClient, AmbiguityItem
from ts_converter.cache import TranslationCache
from ts_converter.config import Config
from ts_converter.mapping import MappingTables
from ts_converter.utils import extract_context

logger = logging.getLogger(__name__)


def _cache_key(context: str, char: str, offset: int) -> str:
    """结果/缓存键。同一上下文中该字只出现一次时就是原字（已有缓存照常命中）；
    出现多次时附加其在上下文中的位置，避免不同位置的同字共用一个结果。"""
    return char if context.count(char) == 1 else f"{char}@{offset}"


class Converter:
    """繁简/简繁转换器，结合本地字表和 AI 语义判断。"""

    def __init__(
        self,
        mappings: MappingTables,
        ai_client: AIClient,
        cache: TranslationCache,
        config: Optional[Config] = None,
        quality_mode: bool = True,
        cancel_event: Optional["threading.Event"] = None,
    ):
        self.mappings = mappings
        self.ai_client = ai_client
        self.cache = cache
        self.config = config or Config()
        self.quality_mode = quality_mode
        self._cancel_event = cancel_event

    def convert(self, text: str, direction: str) -> str:
        if direction not in ("s2t", "t2s"):
            raise ValueError(f"direction 必须为 's2t' 或 't2s'，当前值: {direction}")
        if direction == "s2t":
            one_map = self.mappings.s2t_one
            many_map = self.mappings.s2t_many
        else:
            one_map = self.mappings.t2s_one
            many_map = self.mappings.t2s_many

        # 1. 扫描歧义字（在原始文本上）
        window = self.config.context_window
        located: dict[int, tuple[str, str]] = {}  # index -> (context, key)
        ambiguous: list[tuple[str, str, int, str]] = []  # (char, context, offset, key)
        for i, ch in enumerate(text):
            if ch in many_map:
                ctx = extract_context(text, i, window)
                offset = min(i, window)  # 该字在 ctx 中的下标
                key = _cache_key(ctx, ch, offset)
                located[i] = (ctx, key)
                if self.cache.lookup(direction, ctx, key) is not None:
                    continue  # 缓存命中，跳过
                ambiguous.append((ch, ctx, offset, key))

        # 2. 批量请求 AI
        batch_size = self.config.batch_size
        ai_results: dict[tuple[str, str], str] = {}  # (ctx, key) -> target
        for start in range(0, len(ambiguous), batch_size):
            if self._cancel_event and self._cancel_event.is_set():
                logger.info("转换已被取消，剩余歧义字使用 fallback")
                break
            batch = ambiguous[start : start + batch_size]
            items = [
                AmbiguityItem(context=ctx, char=ch, candidates=many_map[ch], offset=offset)
                for ch, ctx, offset, _ in batch
            ]
            resolved = self.ai_client.resolve(
                items,
                direction=direction,
                fallback_on_error=(self.config.on_api_error == "fallback"),
                quality_mode=self.quality_mode,
                is_cancelled_callback=(
                    self._cancel_event.is_set if self._cancel_event else None
                ),
            )
            for (_, ctx, _, key), target in zip(batch, resolved):
                if target is None:
                    # API 失败/未解析项：本次转换走 fallback，不写入缓存，
                    # 避免猜测值永久取代后续的 AI 判断
                    continue
                self.cache.store(direction, ctx, key, target)
                ai_results[(ctx, key)] = target

        # 3. 应用转换
        chars = list(text)
        for i, ch in enumerate(chars):
            if ch in many_map:
                ctx, key = located[i]
                # 优先检查本次转换的 AI 结果（防缓存被外部清空）
                local = ai_results.get((ctx, key))
                if local is not None:
                    chars[i] = local
                else:
                    cached = self.cache.lookup(direction, ctx, key)
                    if cached is not None:
                        chars[i] = cached
                    else:
                        chars[i] = many_map[ch][0] if many_map.get(ch) else ch  # fallback
            elif ch in one_map:
                chars[i] = one_map[ch]
        return "".join(chars)
