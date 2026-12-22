"""/recall, /memory status, /help 处理器"""
from src.commands.base import CommandResult
from src.memory.recall import RecallCandidates, search_vectors

_HELP_TEXT = """/fact list [分类]      — 列出已置顶事实（默认最多 N 条；/fact list all 可看全部）
/fact add [分类:] 内容  — 记住一件关于你的事
/fact delete <序号|词>  — 忘记某件事
/recall <关键词>        — 查找与关键词相关的记忆
/recall --history <主题> — V3 单次查询含归档明细（需历史权限）
/memory status         — 查看记忆系统状态
/topic [回忆|生活|自己|随机] — 让 AI 主动起一个新话题
/help                  — 显示本帮助

分类：habit（习惯）/ preference（偏好）/ taboo（禁忌）/ relationship（关系）/ other

示例：
  /fact add 习惯: 每天深夜写代码
  /fact delete 1
  /recall 咖啡"""


def _get_manager(session, app):
    managers = getattr(app.state, "memory_managers", {})
    return managers.get(session.profile_id)


_DEFAULT_RECALL_LIMIT = 10   # 默认召回条数
_VEC_DIST_THRESHOLD   = 0.92  # 向量距离阈值（越大越宽松；cosine distance: 0=完全相同）


async def handle_recall(query: str, session, app) -> CommandResult:
    """
    支持可选数量前缀：/recall [<n>] <关键词>
    示例：
      /recall 用户穿的衣服         → 默认召回 10 条
      /recall 5 用户穿的衣服       → 召回 5 条
    """
    query = (query or "").strip()
    if not query:
        return CommandResult(
            context_for_llm=(
                "[命令执行结果 · /recall]\n"
                "没有提供查询关键词。请告诉用户用法：/recall [条数] <关键词>"
            )
        )

    # 解析可选的数量前缀
    limit = _DEFAULT_RECALL_LIMIT
    parts = query.split(maxsplit=1)
    if len(parts) >= 2 and parts[0].isdigit():
        limit = max(1, min(int(parts[0]), 30))
        query = parts[1].strip()
    if not query:
        return CommandResult(
            context_for_llm="[命令执行结果 · /recall]\n没有提供查询关键词。"
        )

    mgr = _get_manager(session, app)
    if not mgr:
        return CommandResult(context_for_llm="[命令执行结果 · /recall]\n记忆系统尚未初始化。")

    from src.memory.v3.host import is_v3
    if is_v3(mgr):
        from src.memory.v3.recall import select
        if not mgr._cfg.get("enabled"):
            return CommandResult(context_for_llm="[Memory disabled]")
        flag, _, target = query.partition(" ")
        if flag == "--history":
            # This branch can only be reached by a direct user command. A
            # worker-authored tool argument cannot grant itself history access.
            from src.agent.business_tools import approved_history, call_business_tool
            target = target.strip()
            if not target or len(target) > 500:
                return CommandResult(context_for_llm="[Usage: /recall --history <topic>]")
            try:
                with approved_history(app, session, query=target):
                    result = await call_business_tool(app, session, "memory_search", {
                        "query":target, "timeline":True, "history":True, "limit":min(limit,10)})
            except ValueError:
                result = {}
            if not result.get("ok"):
                return CommandResult(context_for_llm="[History unavailable for this request]")
            entries = [f"- {item.get('date') or ''} {item['content'][:500]}" for item in result["items"]]
            header = f"[Authorized history. Showing {len(entries)} of {result['total']} records.]"
            return CommandResult(context_for_llm="\n".join([header, *entries]))
        matches = select(mgr, query, limit=min(20, max(1, limit)))
        lines = [f"- {f.contextual_content()}" for f in matches]
        return CommandResult(context_for_llm="[Memory]\n" + ("\n".join(lines) or "No matching records."))

    def keyword_matches(pool, sources):
        matches = {}
        for source in sources.values():
            if query in source.content:
                fact = pool.resolve(source.id)
                matches.setdefault(fact.content, fact)
        return list(matches.values())[:limit]

    pool = RecallCandidates(mgr.facts)
    sources = pool.ranked_sources()
    facts = keyword_matches(pool, sources)
    vector_rows = []
    if len(facts) < limit and mgr.vectors and mgr.vectors.is_available():
        vec_limit = min(limit - len(facts) + 3, 20)
        vector_rows = search_vectors(mgr.vectors, query, vec_limit)
        pool = RecallCandidates(mgr.facts)
        sources = pool.ranked_sources()
        facts = keyword_matches(pool, sources)

    results = []
    seen_contents = set()
    for fact in facts:
        hours = (import_time() - fact.updated_at) / 3600
        age = _format_age(hours)
        results.append(f"- {fact.content}（{fact.category}，{age}前）")
        seen_contents.add(fact.content)

    if vector_rows:
        cold_distance = min(_VEC_DIST_THRESHOLD, float(mgr._cfg.get("semantic_distance", 0.45)))
        for fact, distance in pool.vector_hits(
            sources, vector_rows, mgr.fact_vector_matches, _VEC_DIST_THRESHOLD, cold_distance=cold_distance,
        ):
            if len(results) >= limit:
                break
            content = fact.content
            if content not in seen_contents:
                sim_pct = max(0, 100 - int(distance * 100))
                results.append(f"- [语义相关·相似度{sim_pct}%] {content}")
                seen_contents.add(content)

    if not results:
        return CommandResult(
            context_for_llm=(
                f"[命令执行结果 · /recall {query}]\n"
                f"关于「{query}」没有找到相关记忆。\n"
                "请自然地告诉用户没有找到，可以稍带遗憾。"
            )
        )

    body = "\n".join(results)
    return CommandResult(
        context_for_llm=(
            f"[命令执行结果 · /recall {query}（共 {len(results)} 条）]\n"
            f"关于「{query}」的相关记忆检索结果如下，请根据这些记忆用自然语言告诉用户你记得什么：\n"
            f"---\n{body}"
        )
    )


async def handle_memory_status(session, app) -> CommandResult:
    mgr = _get_manager(session, app)
    if not mgr:
        return CommandResult(
            context_for_llm=(
                "[命令执行结果 · /memory status]\n"
                "记忆系统尚未初始化。请告知用户。"
            )
        )

    s = mgr.status()
    src = s.get("facts_by_source", {})
    vec_line = (f"向量库：可用，共 {s['vector_count']} 条，模型 {s['vector_provider']}"
                if s["vector_ok"] else "向量库：未启用")
    summary_line = f"对话摘要：已有 {s['summary_count']} 天的回忆"

    return CommandResult(
        context_for_llm=(
            "[命令执行结果 · /memory status]\n"
            "以下是你的记忆系统当前状态，请用角色合适的方式（可以带点俏皮/感慨）告诉用户：\n"
            f"事实库：{s['facts_count']} 条（manual {src.get('manual', 0)} / auto {src.get('auto', 0)} / reflection {src.get('reflection', 0)}）\n"
            f"{vec_line}\n"
            f"{summary_line}"
        )
    )


_HELP_EN = """/fact list [category] — List pinned facts. Use all to show every entry.
/fact add [category:] text — Remember a fact
/fact delete <number or phrase> — Forget a fact
/recall <query> — Search memories
/recall --history <topic> — Include archived details for this V3 query with history access
/memory status — View memory status
/topic — Start a new topic
/help — Show command help

Categories: habit, preference, taboo, relationship, other"""


def handle_help() -> CommandResult:
    from src.config.prompt_loader import get_locale
    return CommandResult(
        direct_response=_HELP_EN if get_locale() == "en" else _HELP_TEXT,
        bypass_llm=True,
    )


def import_time():
    import time
    return time.time()


def _format_age(hours: float) -> str:
    if hours < 1:
        return f"{int(hours * 60)} 分钟"
    if hours < 24:
        return f"{int(hours)} 小时"
    return f"{int(hours / 24)} 天"
