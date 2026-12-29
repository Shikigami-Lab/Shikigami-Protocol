"""Match the mock response and stream types to the installed OpenAI client."""
import httpx
from openai import DefaultAsyncHttpxClient

if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
    sdk_http = httpx
else:
    import httpx2 as sdk_http
