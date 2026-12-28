"""Run-bound tool dispatch. The runtime owns admission, cancellation and worker I/O."""
import asyncio

from src.agent.projection import safe_text, remember_result
from src.agent.public_topics import is_public_query, search_query
from src.agent.tool_registry import get_business_tool
from src.usage.context import scope


async def dispatch(runtime, run, name, args, request_id):
    if name == 'web_search' and run.envelope.get('origin') == 'proactive':
        subject = runtime.autonomy.public_topics.get(run.public_topic_id)
        if not isinstance(args, dict) or set(args) != {"query"} or not is_public_query(subject):
            raise ValueError('Proactive web search requires a public query')
        query = search_query(subject, args["query"], run.research_sources.values(), run.model_queries)
        if not query:
            raise ValueError('Proactive web search requires a source-backed public query')
        args = {"query": query}
        query_key = " ".join(query.casefold().split())
        if query_key in run.research_queries or len(run.research_queries) >= 2:
            raise ValueError("Search already attempted or limit reached. Finish with available sources.")
        run.research_queries.add(query_key)
    spec = get_business_tool(name)
    if spec and spec.run_handler:
        result = await spec.run_handler(runtime, run, name, spec.args_model.model_validate(args), request_id)
    elif name == 'tracking_create':
        if args:
            raise ValueError("Use the log definition already bound to this turn")
        result = run.tracking_create()
    elif name == 'task_context':
        result = runtime.task_context(run.session, args.get('run_id', ''), access=run.access,
                                   timers=run.timer_enabled)
    elif name == 'task_search':
        from src.agent.task_search import TaskSearchArgs
        value = TaskSearchArgs.model_validate(args)
        from src.agent.action_recall import recall
        result = await asyncio.to_thread(recall, runtime, run.session, value,
                                         include_artifacts=run.access['workspace_enabled'])
    elif name == 'workspace_describe':
        from src.agent.workspace_catalog import FileDescription
        from src.agent.workspace import worker_relative_path
        value = FileDescription.model_validate(args)
        value.path = worker_relative_path(value.path)
        def describe():
            with runtime._state_lock:
                runtime._authorize(run)
                from src.agent.file_effects import defer
                fields = value.model_dump(exclude_unset=True)
                if defer(run, value.path, (name, str(request_id)), (name, fields, request_id)):
                    return {"ok": True, "pending_publication": True}
                runtime.catalog.describe(run.profile_id, **fields)
                return {'ok': True}
        result = await asyncio.to_thread(describe)
    elif name.startswith('todo_'):
        def execute():
            from src.agent.todo_tools import execute_todo
            with runtime._state_lock:
                runtime._authorize(run)
                return execute_todo(runtime, run, name, args, request_id)
        result = await asyncio.to_thread(execute)
    else:
        from src.agent.business_tools import call_business_tool
        if run.origin == "reflection":
            with scope(run.profile_id, "tools_reflection", run.id):
                result = await call_business_tool(runtime.app, run.session, name, args, run=run)
        else:
            result = await call_business_tool(runtime.app, run.session, name, args)
    runtime._authorize(run)
    if result.get('ok') is False:
        error = result.get('error') or {}
        raise ValueError(safe_text(error.get('message', 'Tool failed; no reliable results are available')))
    if name == 'web_search' and run.envelope.get('origin') == 'proactive':
        from src.agent.web_gateway import _request as validate_fetch

        sources = []
        for row in result.get('results', []):
            url = row.get('url', '')
            try:
                validate_fetch({"url": url})
            except ValueError:
                continue
            if len(run.research_fetch_urls) < 60:
                run.research_fetch_urls.add(url)
            if row.get("title"):
                source = {"title": row["title"], "url": url, "snippet": row.get("snippet", "")[:700]}
                sources.append(source)
                if len(run.research_sources) < 6:
                    run.research_sources[url] = source
        # Keep both result batches even if the six-source sharing limit is reached.
        run.research_batches.append({"query": args["query"], "results": sources})
    remember_result(run, name, result)
    return result
