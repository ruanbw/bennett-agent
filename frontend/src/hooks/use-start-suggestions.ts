/**
 * 空对话页起步建议的数据源：优先用「根据最近会话生成」的个性化建议，拿不到就退回内置示例。
 *
 * 几条刻意的取舍：
 * - **内置示例先上屏**：生成是一次网络 + 模型调用，等它回来才渲染会让空对话页白屏几秒；
 *   生成成功后原地替换，失败则什么都不用做（本来就在展示兜底内容）。
 * - **只在真的要看时请求**：`active` 要求「空会话 + 输入框为空」。用户建完会话直接打字
 *   时不该白打一次模型。
 * - **「换一批」先翻本地、再请模型**：生成时一次多要几条（服务端最多 6 条），展示 4 条，
 *   剩下的本地翻页；翻完了才带着「避免重复」的排除项重新生成。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import {
  loadRecentSuggestionSamples,
  requestStartSuggestions,
} from '../lib/start-suggestion-client';
import {
  availableStartSuggestions,
  hasMoreGeneratedSuggestions,
  padStartSuggestions,
  pickStartSuggestions,
  type StartSuggestion,
} from '../lib/start-suggestions';

/** 与空对话页 2×2 栅格一致；服务端也会按这个数生成。 */
export const START_SUGGESTION_DISPLAY_COUNT = 4;
/** 「换一批」带入排除项的上限；与服务端 `MAX_EXCLUDED_SUGGESTIONS` 一致。 */
const MAX_EXCLUDED = 8;

export interface UseStartSuggestionsParams {
  /** 当前是否处在「空会话且输入框为空」——只有这一刻建议才可见。 */
  active: boolean;
  sessionId: string | null;
  /** 当前选中的模型；生成建议与对话用同一个模型（用户切换后建议也应跟着变）。 */
  model: string | null;
  webSearchAvailable: boolean;
  sandboxAvailable: boolean;
}

export interface UseStartSuggestionsResult {
  suggestions: StartSuggestion[];
  /** 是否显示「换一批」：动态建议总能换；静态示例只在池子大于一屏时显示。 */
  hasMore: boolean;
  refresh: () => void;
}

export function useStartSuggestions({
  active,
  sessionId,
  model,
  webSearchAvailable,
  sandboxAvailable,
}: UseStartSuggestionsParams): UseStartSuggestionsResult {
  // 静态兜底也参与「换一批」：没有生成结果时按钮不能变成死的。
  const [staticOffset, setStaticOffset] = useState(0);
  const [generated, setGenerated] = useState<StartSuggestion[]>([]);
  const [dynamicOffset, setDynamicOffset] = useState(0);

  const abortRef = useRef<AbortController | null>(null);
  // 请求令牌：切会话/换模型后旧响应不许覆盖新状态（AbortController 只挡住网络层，
  // 已经被 await 解析出来的结果仍需在这里丢掉）。
  const requestRef = useRef(0);
  // 同一会话 + 同一模型 + 同一能力只生成一次；用户清空输入框回来时不重复计费。
  const signatureRef = useRef<string | null>(null);

  const fallback = useMemo(
    () =>
      pickStartSuggestions(
        webSearchAvailable,
        staticOffset,
        START_SUGGESTION_DISPLAY_COUNT,
        sandboxAvailable,
      ),
    [webSearchAvailable, staticOffset, sandboxAvailable],
  );

  const fetchBatch = useCallback(
    async (excludeTexts: string[]) => {
      const token = requestRef.current + 1;
      requestRef.current = token;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      try {
        const samples = await loadRecentSuggestionSamples(sessionId);
        if (controller.signal.aborted || token !== requestRef.current) return;
        // 新用户没有历史：省掉一次必然空手（或只能给通用建议）的模型调用
        if (samples.length === 0) return;

        const next = await requestStartSuggestions({
          model,
          samples,
          webSearchAvailable,
          sandboxAvailable,
          exclude: excludeTexts,
          signal: controller.signal,
        });
        if (controller.signal.aborted || token !== requestRef.current) return;
        if (next.length === 0) return;

        setGenerated(next);
        setDynamicOffset(0);
      } catch (error) {
        // IndexedDB 读取失败等本地异常：与模型失败同样处理，继续用内置示例。
        console.warn('读取最近会话失败，使用内置起步建议:', error);
      }
    },
    [model, sandboxAvailable, sessionId, webSearchAvailable],
  );

  // 会话 / 模型 / 能力任一变化都重新生成；同一组合只生成一次。
  const signature = `${sessionId ?? ''}|${model ?? ''}|${webSearchAvailable}|${sandboxAvailable}`;
  useEffect(() => {
    if (!active) return;
    if (signatureRef.current === signature) return;
    signatureRef.current = signature;
    void fetchBatch([]);
  }, [active, fetchBatch, signature]);

  // 卸载时取消在途请求：组件已经没了，回来也没有接收者。
  useEffect(
    () => () => {
      abortRef.current?.abort();
    },
    [],
  );

  // 能力旗标可能在生成之后变化（管理员刚配上搜索 Key）。服务端已按当时的能力裁过，
  // 这里再按当前能力兜一次：一条此刻点开必然失败的示例，比少一条更伤。
  const visibleGenerated = useMemo(
    () =>
      generated.filter((suggestion) => {
        if (suggestion.icon === 'search' && !webSearchAvailable) return false;
        if (suggestion.icon === 'computer' && !sandboxAvailable) return false;
        return true;
      }),
    [generated, sandboxAvailable, webSearchAvailable],
  );

  /**
   * 一屏建议：个性化结果优先，不足一屏时用内置示例补齐。
   *
   * 模型有时只回 1–2 条（或大部分被能力裁掉），留一个残缺栅格既难看也浪费空位；
   * 补位项与当前展示按文案去重，不会出现两个一样的按钮。
   */
  const suggestions = useMemo(() => {
    const primary =
      visibleGenerated.length > 0
        ? visibleGenerated.slice(dynamicOffset, dynamicOffset + START_SUGGESTION_DISPLAY_COUNT)
        : fallback;
    return padStartSuggestions(
      primary,
      availableStartSuggestions(webSearchAvailable, sandboxAvailable),
      START_SUGGESTION_DISPLAY_COUNT,
    );
  }, [dynamicOffset, fallback, sandboxAvailable, visibleGenerated, webSearchAvailable]);

  const hasMore =
    visibleGenerated.length > 0 ||
    availableStartSuggestions(webSearchAvailable, sandboxAvailable).length > suggestions.length;

  const refresh = useCallback(() => {
    // 1) 生成时多要的条目还没展示完：本地翻页，零成本
    if (hasMoreGeneratedSuggestions(visibleGenerated, dynamicOffset, START_SUGGESTION_DISPLAY_COUNT)) {
      setDynamicOffset((offset) => offset + START_SUGGESTION_DISPLAY_COUNT);
      return;
    }
    // 2) 没有个性化建议：照旧循环内置示例池
    if (generated.length === 0) {
      setStaticOffset((offset) => offset + fallback.length);
      return;
    }
    // 3) 这一批看完了：请模型换一批，并带上刚看过的文案避免重复
    void fetchBatch(visibleGenerated.map((suggestion) => suggestion.text).slice(0, MAX_EXCLUDED));
  }, [dynamicOffset, fallback.length, fetchBatch, generated.length, visibleGenerated]);

  return { suggestions, hasMore, refresh };
}
