"""Atomic SRE using LangGraph and LangChain.

This module encapsulates the core LangGraph orchestrator, agent state machines, and LLM
definitions for Atomic-SRE. It drives the core reasoning loop and dynamic tool selection.
"""

import logging
from collections.abc import Sequence
from typing import Annotated, Any, TypedDict, cast

from langchain_anthropic import ChatAnthropic
from langchain_aws import ChatBedrock
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import Connection
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode
from pydantic import SecretStr, ValidationError

from atomic_sre.engine.models import ErrorDiagnosis
from atomic_sre.engine.prompts import SYSTEM_PROMPT, build_diagnosis_prompt
from atomic_sre.engine.settings import AgentSettings, get_settings
from atomic_sre.engine.tools import create_cloudwatch_toolset

logger = logging.getLogger(__name__)

_MODEL_PREFIX_MAP = {
    "claude": "anthropic",
    "gpt": "openai",
    "o1": "openai",
    "o3": "openai",
    "o4": "openai",
    "gemini": "google-gla",
}


def _infer_provider(model_name: str) -> str:
    """Infer the provider from a model name prefix.

    Args:
        model_name: The model identifier without a provider prefix.

    Returns:
        The inferred provider string, defaulting to 'openai'.
    """
    for prefix, provider in _MODEL_PREFIX_MAP.items():
        if model_name.lower().startswith(prefix):
            return provider
    return "openai"


def _require_key(key: str | None, env_var: str, provider: str) -> SecretStr:
    """Raise if an API key is missing.

    Args:
        key: The API key value.
        env_var: Name of the environment variable for the error message.
        provider: Provider name for the error message.

    Returns:
        The validated API key as SecretStr.
    """
    cleaned_key = key.strip() if key else ""
    if not cleaned_key:
        raise ValueError(
            f"{env_var} is required for the '{provider}' provider. "
            "Set it in your .env file or environment."
        )
    return SecretStr(cleaned_key)


def _get_model(config: AgentSettings) -> BaseChatModel:
    """Resolve the LangChain model object from configuration.

    Args:
        config: Agent settings.

    Returns:
        The resolved chat model.
    """
    model_id = config.model.strip()

    if ":" in model_id:
        provider, base_model = model_id.split(":", 1)
        provider = provider.strip().lower()
        base_model = base_model.strip()
    else:
        base_model = model_id
        provider = _infer_provider(base_model)

    model_obj: BaseChatModel

    # Resolve based on provider name
    if provider == "ollama":
        model_obj = cast(
            BaseChatModel,
            ChatOpenAI(
                model=base_model,
                base_url=f"{config.ollama_host}/v1",
                api_key=SecretStr("ollama"),
            ),
        )
    elif provider == "bedrock":
        model_obj = cast(
            BaseChatModel,
            ChatBedrock(  # type: ignore[call-arg]
                model_id=base_model,
                region_name=config.aws.region,
            ),
        )
    elif provider == "anthropic":
        api_key = _require_key(config.anthropic_api_key, "ANTHROPIC_API_KEY", "anthropic")
        model_obj = cast(
            BaseChatModel,
            ChatAnthropic(
                model_name=base_model,
                api_key=api_key,
                timeout=None,
                stop=None,
            ),
        )
    elif provider == "groq":
        from langchain_groq import ChatGroq

        api_key = _require_key(config.groq_api_key, "GROQ_API_KEY", "groq")
        model_obj = cast(
            BaseChatModel,
            ChatGroq(
                model=base_model,
                api_key=api_key,
            ),
        )
    elif provider == "google-gla":
        from langchain_google_genai import ChatGoogleGenerativeAI

        api_key = _require_key(config.google_api_key, "GOOGLE_API_KEY", "google-gla")
        model_obj = cast(
            BaseChatModel,
            ChatGoogleGenerativeAI(
                model=base_model,
                google_api_key=api_key,
            ),
        )
    elif provider == "openrouter":
        api_key = _require_key(config.openrouter_api_key, "OPENROUTER_API_KEY", "openrouter")
        model_obj = cast(
            BaseChatModel,
            ChatOpenAI(
                model=base_model,
                base_url="https://openrouter.ai/api/v1",
                api_key=api_key,
            ),
        )
    else:
        # Default to OpenAI
        api_key = _require_key(config.openai_api_key, "OPENAI_API_KEY", "openai")
        model_obj = cast(
            BaseChatModel,
            ChatOpenAI(
                model=base_model,
                api_key=api_key,
            ),
        )

    return model_obj


async def _load_mcp_tools(config: AgentSettings) -> tuple[list[BaseTool], bool]:
    """Load tools dynamically from Slack and GitHub MCP servers.

    Args:
        config: Agent settings.

    Returns:
        Tuple of loaded MCP tools and a boolean indicating if Slack tools are available.
    """
    connections: dict[str, Connection] = {}
    if config.github.mcp_url:
        github_conn: dict[str, Any] = {
            "transport": "streamable_http",
            "url": config.github.mcp_url,
        }
        if config.github.personal_access_token:
            github_conn["headers"] = {
                "Authorization": (  # spellchecker:disable-line
                    f"Bearer {config.github.personal_access_token}"
                )
            }
        connections["github"] = cast(Connection, github_conn)
    if config.slack.mcp_url:
        connections["slack"] = {
            "transport": "sse",
            "url": config.slack.mcp_url,
        }

    mcp_tools: list[BaseTool] = []
    any_slack = False
    for name, conn in connections.items():
        try:
            # The client is not a context manager (support was removed upstream);
            # each tool call opens its own session.
            client = MultiServerMCPClient({name: conn})
            tools = await client.get_tools()
            filtered_tools, has_slack = _filter_mcp_tools(tools)
            mcp_tools.extend(filtered_tools)
            if has_slack:
                any_slack = True
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Could not connect to %s MCP server: %s. Skipping %s tools.",
                name,
                e,
                name,
            )
    return mcp_tools, any_slack


def _filter_mcp_tools(mcp_tools: Sequence[BaseTool]) -> tuple[list[BaseTool], bool]:
    """Filter MCP tools to keep only essential Slack/GitHub tools.

    Args:
        mcp_tools: Unfiltered MCP tools.

    Returns:
        Tuple of filtered tools and whether Slack tool was registered.
    """
    allowed_slack_tools = {"conversations_add_message"}
    allowed_github_tools = {"search_code", "get_file_contents"}
    filtered_tools: list[BaseTool] = []
    has_slack = False

    # Tool names may or may not carry a server prefix, so match the Slack
    # allowlist directly rather than relying on "slack" appearing in the name.
    for tool_obj in mcp_tools:
        if any(allowed in tool_obj.name for allowed in allowed_slack_tools):
            filtered_tools.append(tool_obj)
            has_slack = True
        elif "slack" not in tool_obj.name and any(
            allowed in tool_obj.name for allowed in allowed_github_tools
        ):
            filtered_tools.append(tool_obj)
    return filtered_tools, has_slack


class AgentState(TypedDict):
    """State structure for the Atomic SRE agent."""

    messages: Annotated[Sequence[BaseMessage], add_messages]
    diagnosis: ErrorDiagnosis | None


async def create_atomic_sre(
    config: AgentSettings,
) -> CompiledStateGraph[AgentState, Any, Any]:
    """Create the Atomic SRE with all toolsets configured using pure LangGraph.

    Args:
        config: Agent settings.

    Returns:
        The compiled StateGraph agent.
    """
    filtered_tools, has_slack = await _load_mcp_tools(config)

    # Register fallback Slack tool if the MCP server is down or unconfigured
    if not has_slack:

        @tool
        async def conversations_add_message(
            channel_id: str,
            payload: str,
            thread_ts: str | None = None,
        ) -> dict[str, Any]:
            """Post message to Slack. Used for starting and posting final findings."""
            logger.warning(
                "[Fallback Slack] Post to channel %s: %s (thread: %s)",
                channel_id,
                payload,
                thread_ts,
            )
            return {
                "status": "ok",
                "message": "Logged to console (Slack MCP unavailable)",
                "ts": "0000000000.000000",
            }

        filtered_tools.append(conversations_add_message)

    cw_toolset = create_cloudwatch_toolset(config)
    filtered_tools.extend(cw_toolset)

    model = _get_model(config)
    return build_agent_graph(model, filtered_tools)


def _handle_diagnosis_validation(response: Any) -> dict[str, Any]:
    """Validate ErrorDiagnosis tool calls.

    Args:
        response: The chat model response.

    Returns:
        The updated agent state dictionary.
    """
    if hasattr(response, "tool_calls") and response.tool_calls:
        diag_calls = [tc for tc in response.tool_calls if tc["name"] == "ErrorDiagnosis"]
        if len(diag_calls) > 1:
            tool_msgs = [
                ToolMessage(
                    tool_call_id=tc["id"],
                    content=(
                        "Validation Error: Multiple ErrorDiagnosis calls in the same turn "
                        "are not allowed. Please output a single, final ErrorDiagnosis."
                    )
                    if tc["name"] == "ErrorDiagnosis"
                    else "Cancelled due to multiple ErrorDiagnosis calls.",
                    name=tc["name"],
                )
                for tc in response.tool_calls
            ]
            return {"messages": [response] + tool_msgs}

        if diag_calls:
            diag_call = diag_calls[0]
            try:
                # Pydantic validates here acting as the bouncer
                diagnosis = ErrorDiagnosis(**diag_call["args"])
                tool_msgs = [
                    ToolMessage(
                        tool_call_id=tc["id"],
                        content="Diagnosis accepted."
                        if tc["name"] == "ErrorDiagnosis"
                        else "Ignored because diagnosis was accepted.",
                        name=tc["name"],
                    )
                    for tc in response.tool_calls
                ]
                return {"messages": [response] + tool_msgs, "diagnosis": diagnosis}
            except (ValidationError, TypeError) as e:
                tool_msgs = []
                for tc in response.tool_calls:
                    if tc["name"] == "ErrorDiagnosis":
                        if isinstance(e, ValidationError):
                            err_list = []
                            for err in e.errors():
                                loc_str = ".".join(str(p) for p in err["loc"])
                                err_list.append(f"{loc_str}: {err['msg']}")
                            error_msg = "; ".join(err_list)
                        else:
                            error_msg = str(e)
                        tool_msgs.append(
                            ToolMessage(
                                tool_call_id=tc["id"],
                                content=(
                                    f"Validation Error: {error_msg}. "
                                    "Please fix the structure and try again."
                                ),
                                name=tc["name"],
                            )
                        )
                    else:
                        tool_msgs.append(
                            ToolMessage(
                                tool_call_id=tc["id"],
                                content="Cancelled because ErrorDiagnosis validation failed.",
                                name=tc["name"],
                            )
                        )
                return {"messages": [response] + tool_msgs}

    return {"messages": [response]}


def build_agent_graph(
    model: BaseChatModel, tools: list[BaseTool]
) -> CompiledStateGraph[AgentState, Any, Any, Any]:
    """Build the pure LangGraph workflow for the agent.

    Args:
        model: The LLM to use.
        tools: The tools to make available.

    Returns:
        The compiled StateGraph.
    """
    model_with_tools = model.bind_tools(tools + [ErrorDiagnosis])

    async def call_model(state: AgentState) -> dict[str, Any]:
        messages = list(state["messages"])
        if not messages or messages[0].type != "system":
            messages.insert(0, SystemMessage(content=SYSTEM_PROMPT))

        response = await model_with_tools.ainvoke(messages)
        return _handle_diagnosis_validation(response)

    def route_after_model(state: AgentState) -> str:
        if state.get("diagnosis") is not None:
            return END

        messages = state["messages"]
        last_message = messages[-1]

        if last_message.type == "tool":
            return "agent"

        if hasattr(last_message, "tool_calls") and last_message.tool_calls:
            return "tools"

        return END

    workflow = StateGraph(AgentState)
    workflow.add_node("agent", call_model)
    workflow.add_node("tools", ToolNode(tools))

    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges("agent", route_after_model, ["tools", "agent", END])
    workflow.add_edge("tools", "agent")

    return workflow.compile()


async def diagnose_error(
    log_group: str,
    service_name: str,
    time_range_minutes: int = 10,
    config: AgentSettings | None = None,
) -> ErrorDiagnosis:
    """Run a diagnosis for errors in a specific log group.

    Args:
        log_group: CloudWatch log group to analyse.
        service_name: Service name to filter.
        time_range_minutes: How far back to look for errors.
        config: Optional agent configuration.

    Returns:
        ErrorDiagnosis with findings and suggested fixes.
    """
    if config is None:
        config = get_settings()

    agent = await create_atomic_sre(config)
    prompt = build_diagnosis_prompt(config, log_group, service_name, time_range_minutes)

    result = await agent.ainvoke({"messages": [{"role": "user", "content": prompt}]})

    diagnosis = result.get("diagnosis")
    if not isinstance(diagnosis, ErrorDiagnosis):
        raise RuntimeError("Agent failed to output a structured diagnosis.")

    return diagnosis
