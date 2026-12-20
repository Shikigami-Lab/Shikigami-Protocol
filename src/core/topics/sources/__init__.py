"""话题来源实现包。import 各来源模块以触发 @register_topic_source。"""
from src.core.topics.sources import web_research  # noqa: F401
from src.core.topics.sources import project  # noqa: F401
from src.core.topics.sources import conversation_recall    # noqa: F401
from src.core.topics.sources import user_life              # noqa: F401
from src.core.topics.sources import ai_self                # noqa: F401
from src.core.topics.sources import random_api             # noqa: F401
from src.core.topics.sources import user_todo_review       # noqa: F401
