"""Bind the effective embedding configuration without probing the provider."""
from urllib.parse import urlsplit

from .. import embedding
from .budget import BudgetDenied, Rates


def _binding(cfg):
    provider, base = embedding.embedding_endpoint(cfg)
    if (provider not in ("gemini", "openai_compat") or not base.startswith("https://")
            or any(c in base for c in "?#@\\") or any(c.isspace() for c in base)):
        return None
    target = urlsplit(base)
    if not target.hostname or target.port == 0:
        return None
    key = embedding.resolve_embedding_api_key(cfg, require_binding=True)
    return embedding.embedding_key_binding(cfg, key) if key else None


def bind(m) -> None:
    """Call on manager creation and configuration refresh. No send authority implied."""
    from .vectors import _route

    m.v3_vector_policy = None
    m._v3_query_cache = ()
    try:
        route = _route(m)
        pinned = _binding(m._cfg["embedding"])
    except (KeyError, TypeError, AttributeError, ValueError):
        return
    if not pinned or not route[1]:
        return
    owner = m._profile_id

    def policy(*, profile_id, purpose, model, url, texts):
        if getattr(m, "v3_vector_current", lambda: True)() is not True:
            raise BudgetDenied("stale embedding manager")
        _, name, base = route
        if (profile_id != owner or purpose not in ("index", "query")
                or _route(m) != route or model != name or url != base + "embeddings"
                or _binding(m._cfg["embedding"]) != pinned):
            raise BudgetDenied("embedding binding changed")
        quote = getattr(m, "v3_vector_rates", None)
        if quote is not None:
            terms = quote(profile_id=profile_id, purpose=purpose, model=model, url=url, texts=texts)
            if terms is not None:
                if not isinstance(terms, tuple) or len(terms) != 2 or not isinstance(terms[0], Rates):
                    raise BudgetDenied("invalid embedding quote")
                return terms
        if base == embedding.GEMINI_EMBEDDING_URL and model == "gemini-embedding-001":
            # Standard tariff at 10 CNY/USD. Reserve the full input window per item.
            return Rates(1500, 0), 2048 * len(texts)
        # Count-only mode. This estimate never authorizes a monetary limit.
        return None, sum(len(s.encode()) + 256 for s in texts)

    policy.key_binding = pinned
    m.v3_vector_policy = policy
