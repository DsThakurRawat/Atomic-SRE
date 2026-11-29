"""Tests for the LangGraph orchestrator in engine/orchestrator.py."""

import asyncio
import logging
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, tool
from langchain_openai import ChatOpenAI
from langgraph.graph import END

from atomic_sre.engine import orchestrator
from atomic_sre.engine.models import ErrorDiagnosis
from atomic_sre.engine.orchestrator import (
    _filter_mcp_tools,
    _get_model,
    _handle_diagnosis_validation,
    _load_mcp_tools,
    _require_key,
    build_agent_graph,
    create_atomic_sre,
    diagnose_error,
)
from atomic_sre.engine.prompts import SYSTEM_PROMPT
from atomic_sre.engine.settings import AgentSettings, AWSSettings, GitHubSettings, SlackSettings

VALID_DIAGNOSIS_ARGS: dict[str, Any] = {
    "summary": "Database connection pool exhausted",
    "root_cause": "Connections are not released in the retry handler",
    "affected_services": ["checkout"],
}


# --------------------------------------------------------------------------- helpers


class ScriptedChatModel(BaseChatModel):
    """Chat model that replays a fixed list of responses and records its inputs."""

    responses: list[AIMessage]
    calls: list[list[BaseMessage]] = []
    bound_tools: list[Any] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ScriptedChatModel":
        """Record the bound tools and return self."""
        self.bound_tools = list(tools)
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls.append(list(messages))
        if not self.responses:
            raise AssertionError("ScriptedChatModel ran out of responses")
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])


def _ai_tool_call(name: str, args: Any, call_id: str = "call-1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _mock_tool(name: str) -> MagicMock:
    mock = MagicMock(spec=BaseTool)
    mock.name = name
    return mock


@tool
def lookup_logs(query: str) -> str:
    """Return canned log lines for a query."""
    return f"logs for {query}"


@pytest.fixture
def settings() -> AgentSettings:
    """Explicit settings that ignore the user's .env file.

    AgentSettings fields are aliased, so keys must be passed by alias (e.g. MODEL).
    """
    return AgentSettings(
        _env_file=None,
        MODEL="openai:gpt-4o",
        OPENAI_API_KEY="test-key",
        aws=AWSSettings(_env_file=None),  # type: ignore[call-arg]
        github=GitHubSettings(  # type: ignore[call-arg]
            _env_file=None,
            personal_access_token="ghp_test",
            mcp_url="https://github.example/mcp/",
            owner="acme",
            repo="shop",
            ref="main",
        ),
        slack=SlackSettings(  # type: ignore[call-arg]
            _env_file=None, channel_id="C123", mcp_url="http://slack.example/sse"
        ),
    )


# --------------------------------------------------------------------------- _require_key


class TestRequireKey:
    """Tests for _require_key."""

    def test_returns_stripped_secret(self) -> None:
        """A valid key is stripped and wrapped in SecretStr."""
        assert _require_key("  abc \n", "X_KEY", "x").get_secret_value() == "abc"

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_missing_key_raises_with_env_var_and_provider(self, value: str | None) -> None:
        """Missing keys name both the env var and provider in the error."""
        with pytest.raises(ValueError, match=r"X_KEY is required for the 'x' provider"):
            _require_key(value, "X_KEY", "x")


# --------------------------------------------------------------------------- _get_model


class TestGetModelRemainingProviders:
    """Provider branches not covered by test_get_model.py."""

    def test_groq(self, settings: AgentSettings) -> None:
        """groq: prefix returns ChatGroq."""
        from langchain_groq import ChatGroq

        settings.model = "groq:llama-3.3-70b"
        settings.groq_api_key = "k"
        assert isinstance(_get_model(settings), ChatGroq)

    def test_google(self, settings: AgentSettings) -> None:
        """Bare gemini model routes to ChatGoogleGenerativeAI."""
        from langchain_google_genai import ChatGoogleGenerativeAI

        settings.model = "gemini-2.0-flash"
        settings.google_api_key = "k"
        assert isinstance(_get_model(settings), ChatGoogleGenerativeAI)

    def test_openrouter_uses_openrouter_base_url(self, settings: AgentSettings) -> None:
        """openrouter: prefix uses ChatOpenAI pointed at OpenRouter."""
        settings.model = "openrouter:meta/llama"
        settings.openrouter_api_key = "k"
        model = _get_model(settings)
        assert isinstance(model, ChatOpenAI)
        assert model.openai_api_base == "https://openrouter.ai/api/v1"
        assert model.model_name == "meta/llama"

    def test_unknown_provider_prefix_falls_back_to_openai(self, settings: AgentSettings) -> None:
        """An unrecognised provider prefix falls through to OpenAI."""
        settings.model = "mystery:some-model"
        model = _get_model(settings)
        assert isinstance(model, ChatOpenAI)
        assert model.model_name == "some-model"

    def test_provider_prefix_is_case_insensitive(self, settings: AgentSettings) -> None:
        """Provider prefixes are lower-cased."""
        settings.model = "OLLAMA:llama3"
        assert "11434/v1" in str(_get_model(settings).openai_api_base)  # type: ignore[attr-defined]

    def test_model_id_keeps_colons_after_provider(self, settings: AgentSettings) -> None:
        """Only the first colon separates provider from model id."""
        settings.model = "ollama:llama3:8b"
        assert _get_model(settings).model_name == "llama3:8b"  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        ("model_id", "field", "env_var"),
        [
            ("openai:gpt-4o", "openai_api_key", "OPENAI_API_KEY"),
            ("groq:llama", "groq_api_key", "GROQ_API_KEY"),
            ("google-gla:gemini-2.0-flash", "google_api_key", "GOOGLE_API_KEY"),
            ("openrouter:x", "openrouter_api_key", "OPENROUTER_API_KEY"),
        ],
    )
    def test_missing_key_per_provider(
        self, settings: AgentSettings, model_id: str, field: str, env_var: str
    ) -> None:
        """Each keyed provider raises naming its own env var."""
        settings.model = model_id
        setattr(settings, field, None)
        with pytest.raises(ValueError, match=env_var):
            _get_model(settings)


# --------------------------------------------------------------------------- _filter_mcp_tools


class TestFilterMcpToolsUnprefixed:
    """The MCP client does not prefix tool names, so unprefixed names must work."""

    def test_unprefixed_slack_tool_is_kept(self) -> None:
        """Slack MCP's bare conversations_add_message is recognised as Slack."""
        filtered, has_slack = _filter_mcp_tools([_mock_tool("conversations_add_message")])
        assert [t.name for t in filtered] == ["conversations_add_message"]
        assert has_slack is True

    def test_other_unprefixed_slack_tools_are_dropped(self) -> None:
        """Other Slack MCP tools are not in the allowlist."""
        filtered, has_slack = _filter_mcp_tools(
            [_mock_tool("conversations_history"), _mock_tool("channels_list")]
        )
        assert filtered == []
        assert has_slack is False

    def test_slack_prefixed_name_matching_github_allowlist_is_dropped(self) -> None:
        """A Slack tool is never let through by the GitHub allowlist."""
        filtered, _ = _filter_mcp_tools([_mock_tool("slack_search_code")])
        assert filtered == []

    def test_mixed_input_preserves_order(self) -> None:
        """Filtering keeps allowed tools in their original order."""
        tools = [
            _mock_tool("get_file_contents"),
            _mock_tool("delete_repository"),
            _mock_tool("conversations_add_message"),
            _mock_tool("search_code"),
        ]
        filtered, has_slack = _filter_mcp_tools(tools)
        assert [t.name for t in filtered] == [
            "get_file_contents",
            "conversations_add_message",
            "search_code",
        ]
        assert has_slack is True


# --------------------------------------------------------------------------- _load_mcp_tools


class FakeMCPClient:
    """Stand-in for MultiServerMCPClient that serves tools per server name."""

    instances: list["FakeMCPClient"] = []
    tools_by_server: dict[str, list[BaseTool] | Exception] = {}

    def __init__(self, connections: dict[str, Any]) -> None:
        """Record the connections and register the instance."""
        self.connections = connections
        FakeMCPClient.instances.append(self)

    async def __aenter__(self) -> "FakeMCPClient":
        """Mirror upstream: context manager use is unsupported."""
        raise NotImplementedError("context manager support was removed upstream")

    async def __aexit__(self, *args: object) -> None:
        """Exit the context."""
        return None

    async def get_tools(self) -> list[BaseTool]:
        """Return or raise the configured result for this server."""
        (name,) = self.connections
        result = self.tools_by_server[name]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def fake_mcp() -> Any:
    """Patch MultiServerMCPClient with FakeMCPClient."""
    FakeMCPClient.instances = []
    FakeMCPClient.tools_by_server = {"github": [], "slack": []}
    with patch.object(orchestrator, "MultiServerMCPClient", FakeMCPClient):
        yield FakeMCPClient


class TestLoadMcpTools:
    """Tests for _load_mcp_tools."""

    def test_loads_and_filters_tools_from_both_servers(
        self, settings: AgentSettings, fake_mcp: Any
    ) -> None:
        """Tools from GitHub and Slack are loaded, filtered and Slack is detected."""
        fake_mcp.tools_by_server = {
            "github": [_mock_tool("search_code"), _mock_tool("create_issue")],
            "slack": [_mock_tool("conversations_add_message"), _mock_tool("channels_list")],
        }
        tools, has_slack = asyncio.run(_load_mcp_tools(settings))
        assert [t.name for t in tools] == ["search_code", "conversations_add_message"]
        assert has_slack is True

    def test_does_not_use_client_as_context_manager(
        self, settings: AgentSettings, fake_mcp: Any
    ) -> None:
        """Regression: entering the client raises upstream, so it must not be used."""
        fake_mcp.tools_by_server = {"github": [_mock_tool("search_code")], "slack": []}
        tools, _ = asyncio.run(_load_mcp_tools(settings))
        assert [t.name for t in tools] == ["search_code"]

    def test_builds_connection_configs(self, settings: AgentSettings, fake_mcp: Any) -> None:
        """GitHub uses streamable_http with a bearer token; Slack uses SSE."""
        asyncio.run(_load_mcp_tools(settings))
        conns = {name: conn for c in fake_mcp.instances for name, conn in c.connections.items()}
        assert conns["github"] == {
            "transport": "streamable_http",
            "url": "https://github.example/mcp/",
            "headers": {"Authorization": "Bearer ghp_test"},  # spellchecker:disable-line
        }
        assert conns["slack"] == {"transport": "sse", "url": "http://slack.example/sse"}

    def test_each_server_gets_its_own_client(self, settings: AgentSettings, fake_mcp: Any) -> None:
        """One client per server so a failure is isolated."""
        asyncio.run(_load_mcp_tools(settings))
        assert [list(c.connections) for c in fake_mcp.instances] == [["github"], ["slack"]]

    def test_no_auth_header_without_token(self, settings: AgentSettings, fake_mcp: Any) -> None:
        """An empty token sends no headers."""
        settings.github.personal_access_token = ""
        asyncio.run(_load_mcp_tools(settings))
        github = next(c for c in fake_mcp.instances if "github" in c.connections)
        assert "headers" not in github.connections["github"]

    def test_servers_without_url_are_skipped(self, settings: AgentSettings, fake_mcp: Any) -> None:
        """Empty MCP URLs mean no connection is attempted."""
        settings.github.mcp_url = ""
        settings.slack.mcp_url = ""
        tools, has_slack = asyncio.run(_load_mcp_tools(settings))
        assert fake_mcp.instances == []
        assert tools == []
        assert has_slack is False

    def test_failing_server_is_skipped_and_logged(
        self, settings: AgentSettings, fake_mcp: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One unreachable server does not prevent the other from loading."""
        fake_mcp.tools_by_server = {
            "github": ConnectionError("refused"),
            "slack": [_mock_tool("conversations_add_message")],
        }
        with caplog.at_level(logging.WARNING, logger=orchestrator.__name__):
            tools, has_slack = asyncio.run(_load_mcp_tools(settings))
        assert [t.name for t in tools] == ["conversations_add_message"]
        assert has_slack is True
        assert "Could not connect to github MCP server: refused" in caplog.text

    def test_slack_down_reports_no_slack(self, settings: AgentSettings, fake_mcp: Any) -> None:
        """When Slack fails, has_slack is False so the fallback gets registered."""
        fake_mcp.tools_by_server = {"github": [], "slack": OSError("down")}
        _, has_slack = asyncio.run(_load_mcp_tools(settings))
        assert has_slack is False


# -------------------------------------------------------------------- _handle_diagnosis_validation


class TestHandleDiagnosisValidation:
    """Tests for _handle_diagnosis_validation."""

    def test_plain_text_response_passes_through(self) -> None:
        """No tool calls: just the response, no diagnosis."""
        response = AIMessage(content="thinking")
        assert _handle_diagnosis_validation(response) == {"messages": [response]}

    def test_object_without_tool_calls_attribute(self) -> None:
        """Responses lacking tool_calls are tolerated."""
        response = SimpleNamespace(content="x")
        assert _handle_diagnosis_validation(response) == {"messages": [response]}

    def test_non_diagnosis_tool_calls_pass_through(self) -> None:
        """Ordinary tool calls are left for the ToolNode."""
        response = _ai_tool_call("search_code", {"q": "x"})
        result = _handle_diagnosis_validation(response)
        assert result == {"messages": [response]}

    def test_valid_diagnosis_is_accepted(self) -> None:
        """A valid ErrorDiagnosis is parsed and acknowledged."""
        response = _ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS, "d1")
        result = _handle_diagnosis_validation(response)

        diagnosis = result["diagnosis"]
        assert isinstance(diagnosis, ErrorDiagnosis)
        assert diagnosis.summary == VALID_DIAGNOSIS_ARGS["summary"]
        assert diagnosis.affected_services == ["checkout"]

        response_msg, tool_msg = result["messages"]
        assert response_msg is response
        assert isinstance(tool_msg, ToolMessage)
        assert tool_msg.tool_call_id == "d1"
        assert tool_msg.content == "Diagnosis accepted."

    def test_valid_diagnosis_answers_sibling_tool_calls(self) -> None:
        """Every tool call gets a ToolMessage so the history stays well formed."""
        response = AIMessage(
            content="",
            tool_calls=[
                {"name": "search_code", "args": {}, "id": "s1"},
                {"name": "ErrorDiagnosis", "args": VALID_DIAGNOSIS_ARGS, "id": "d1"},
            ],
        )
        result = _handle_diagnosis_validation(response)
        replies = {m.tool_call_id: m.content for m in result["messages"][1:]}
        assert replies == {
            "s1": "Ignored because diagnosis was accepted.",
            "d1": "Diagnosis accepted.",
        }

    def test_invalid_diagnosis_returns_field_errors(self) -> None:
        """Missing required fields are reported by location so the model can retry."""
        response = _ai_tool_call("ErrorDiagnosis", {"summary": "only summary"}, "d1")
        result = _handle_diagnosis_validation(response)
        assert "diagnosis" not in result
        (tool_msg,) = result["messages"][1:]
        assert tool_msg.tool_call_id == "d1"
        assert tool_msg.content.startswith("Validation Error: root_cause: Field required")
        assert tool_msg.content.endswith("Please fix the structure and try again.")

    def test_invalid_nested_field_reports_dotted_location(self) -> None:
        """Nested errors use a dotted path such as suggested_fixes.0.description."""
        args = {**VALID_DIAGNOSIS_ARGS, "suggested_fixes": [{"file_path": "a.py"}]}
        result = _handle_diagnosis_validation(_ai_tool_call("ErrorDiagnosis", args))
        assert "suggested_fixes.0.description: Field required" in result["messages"][1].content

    def test_invalid_diagnosis_cancels_sibling_tool_calls(self) -> None:
        """Sibling tool calls are cancelled when validation fails."""
        response = AIMessage(
            content="",
            tool_calls=[
                {"name": "ErrorDiagnosis", "args": {}, "id": "d1"},
                {"name": "search_code", "args": {}, "id": "s1"},
            ],
        )
        result = _handle_diagnosis_validation(response)
        replies = {m.tool_call_id: m.content for m in result["messages"][1:]}
        assert replies["s1"] == "Cancelled because ErrorDiagnosis validation failed."
        assert replies["d1"].startswith("Validation Error:")

    def test_non_mapping_args_report_type_error(self) -> None:
        """Arguments that cannot be unpacked produce a TypeError message, not a crash."""
        response = SimpleNamespace(
            tool_calls=[{"name": "ErrorDiagnosis", "args": None, "id": "d1"}]
        )
        result = _handle_diagnosis_validation(response)
        assert "diagnosis" not in result
        content = result["messages"][1].content
        assert content.startswith("Validation Error: ")
        assert "mapping" in content

    def test_multiple_diagnoses_are_rejected(self) -> None:
        """Two ErrorDiagnosis calls in one turn are refused, even if both are valid."""
        response = AIMessage(
            content="",
            tool_calls=[
                {"name": "ErrorDiagnosis", "args": VALID_DIAGNOSIS_ARGS, "id": "d1"},
                {"name": "ErrorDiagnosis", "args": VALID_DIAGNOSIS_ARGS, "id": "d2"},
                {"name": "search_code", "args": {}, "id": "s1"},
            ],
        )
        result = _handle_diagnosis_validation(response)
        assert "diagnosis" not in result
        replies = {m.tool_call_id: m.content for m in result["messages"][1:]}
        assert replies["d1"].startswith("Validation Error: Multiple ErrorDiagnosis calls")
        assert replies["d2"] == replies["d1"]
        assert replies["s1"] == "Cancelled due to multiple ErrorDiagnosis calls."


# --------------------------------------------------------------------------- build_agent_graph


def _run_graph(
    responses: list[AIMessage], tools: list[BaseTool] | None = None, **state: Any
) -> tuple[dict[str, Any], ScriptedChatModel]:
    model = ScriptedChatModel(responses=responses)
    graph = build_agent_graph(model, tools or [])
    initial = {"messages": [{"role": "user", "content": "diagnose"}], **state}
    result = asyncio.run(graph.ainvoke(initial))
    return result, model


class TestBuildAgentGraph:
    """End-to-end tests of the compiled graph with a scripted model."""

    def test_binds_tools_plus_error_diagnosis(self) -> None:
        """The model sees the provided tools and ErrorDiagnosis."""
        model = ScriptedChatModel(responses=[])
        build_agent_graph(model, [lookup_logs])
        assert model.bound_tools == [lookup_logs, ErrorDiagnosis]

    def test_immediate_diagnosis_ends_the_run(self) -> None:
        """A valid diagnosis on the first turn ends after one model call."""
        result, model = _run_graph([_ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS)])
        assert isinstance(result["diagnosis"], ErrorDiagnosis)
        assert len(model.calls) == 1

    def test_system_prompt_is_prepended(self) -> None:
        """The system prompt is added when the conversation lacks one."""
        _, model = _run_graph([_ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS)])
        first = model.calls[0][0]
        assert isinstance(first, SystemMessage)
        assert first.content == SYSTEM_PROMPT

    def test_existing_system_prompt_is_not_duplicated(self) -> None:
        """A caller-supplied system message is kept and not doubled."""
        model = ScriptedChatModel(responses=[_ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS)])
        graph = build_agent_graph(model, [])
        asyncio.run(graph.ainvoke({"messages": [SystemMessage(content="custom"), ("user", "go")]}))
        sent = model.calls[0]
        assert [m.type for m in sent] == ["system", "human"]
        assert sent[0].content == "custom"

    def test_tool_call_runs_tool_then_returns_to_agent(self) -> None:
        """Agent -> tools -> agent: the tool result reaches the next model call."""
        result, model = _run_graph(
            [
                _ai_tool_call("lookup_logs", {"query": "5xx"}, "t1"),
                _ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS, "d1"),
            ],
            tools=[lookup_logs],
        )
        assert isinstance(result["diagnosis"], ErrorDiagnosis)
        assert len(model.calls) == 2
        tool_results = [m for m in model.calls[1] if isinstance(m, ToolMessage)]
        assert [(m.tool_call_id, m.content) for m in tool_results] == [("t1", "logs for 5xx")]

    def test_invalid_diagnosis_is_retried(self) -> None:
        """A failed validation loops back to the agent with the error."""
        result, model = _run_graph(
            [
                _ai_tool_call("ErrorDiagnosis", {"summary": "incomplete"}, "d1"),
                _ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS, "d2"),
            ]
        )
        assert result["diagnosis"].root_cause == VALID_DIAGNOSIS_ARGS["root_cause"]
        assert len(model.calls) == 2
        feedback = model.calls[1][-1]
        assert isinstance(feedback, ToolMessage)
        assert str(feedback.content).startswith("Validation Error: root_cause")

    def test_multiple_diagnoses_are_retried(self) -> None:
        """Duplicate diagnoses loop back rather than ending the run."""
        result, model = _run_graph(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "ErrorDiagnosis", "args": VALID_DIAGNOSIS_ARGS, "id": "a"},
                        {"name": "ErrorDiagnosis", "args": VALID_DIAGNOSIS_ARGS, "id": "b"},
                    ],
                ),
                _ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS, "c"),
            ]
        )
        assert isinstance(result["diagnosis"], ErrorDiagnosis)
        assert len(model.calls) == 2

    def test_plain_text_answer_ends_without_diagnosis(self) -> None:
        """A model reply with no tool calls ends the run with no diagnosis."""
        result, model = _run_graph([AIMessage(content="I give up")])
        assert result.get("diagnosis") is None
        assert len(model.calls) == 1
        assert result["messages"][-1].content == "I give up"

    def test_route_after_model_branches(self) -> None:
        """route_after_model maps each state to the right next node."""
        model = ScriptedChatModel(responses=[])
        graph = build_agent_graph(model, [lookup_logs])
        branch = graph.builder.branches["agent"]["route_after_model"]
        route = branch.path.func  # type: ignore[attr-defined]

        diag = ErrorDiagnosis(**VALID_DIAGNOSIS_ARGS)
        tool_msg = ToolMessage(content="x", tool_call_id="1")
        with_calls = _ai_tool_call("lookup_logs", {"query": "q"})

        assert route({"messages": [with_calls], "diagnosis": diag}) == END
        assert route({"messages": [tool_msg]}) == "agent"
        assert route({"messages": [with_calls]}) == "tools"
        assert route({"messages": [AIMessage(content="done")]}) == END


# --------------------------------------------------------------------------- create_atomic_sre


class TestCreateAtomicSre:
    """Tests for create_atomic_sre tool assembly."""

    def _create(
        self, settings: AgentSettings, mcp_tools: list[BaseTool], has_slack: bool
    ) -> tuple[list[BaseTool], MagicMock]:
        captured: dict[str, Any] = {}

        def fake_build(model: Any, tools: list[BaseTool]) -> str:
            captured["model"], captured["tools"] = model, tools
            return "graph"

        async def fake_load(_: AgentSettings) -> tuple[list[BaseTool], bool]:
            return list(mcp_tools), has_slack

        sentinel_model = MagicMock()
        cw_tool = _mock_tool("query_logs")
        with (
            patch.object(orchestrator, "_load_mcp_tools", fake_load),
            patch.object(orchestrator, "create_cloudwatch_toolset", return_value=[cw_tool]),
            patch.object(orchestrator, "_get_model", return_value=sentinel_model),
            patch.object(orchestrator, "build_agent_graph", fake_build),
        ):
            graph: Any = asyncio.run(create_atomic_sre(settings))
        assert graph == "graph"
        assert captured["model"] is sentinel_model
        return captured["tools"], sentinel_model

    def test_fallback_slack_tool_added_when_slack_missing(self, settings: AgentSettings) -> None:
        """Without Slack MCP, a console fallback tool is registered."""
        tools, _ = self._create(settings, [_mock_tool("search_code")], has_slack=False)
        assert [t.name for t in tools] == ["search_code", "conversations_add_message", "query_logs"]

    def test_no_fallback_when_slack_available(self, settings: AgentSettings) -> None:
        """With Slack MCP, no duplicate fallback is registered."""
        slack = _mock_tool("conversations_add_message")
        tools, _ = self._create(settings, [slack], has_slack=True)
        assert tools[0] is slack
        assert [t.name for t in tools] == ["conversations_add_message", "query_logs"]

    def test_fallback_tool_logs_and_returns_ok(
        self, settings: AgentSettings, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The fallback logs the message and mimics a successful Slack response."""
        tools, _ = self._create(settings, [], has_slack=False)
        fallback = tools[0]
        with caplog.at_level(logging.WARNING, logger=orchestrator.__name__):
            result = asyncio.run(
                fallback.ainvoke({"channel_id": "C1", "payload": "hello", "thread_ts": "1.2"})
            )
        assert result["status"] == "ok"
        assert result["ts"] == "0000000000.000000"
        assert "[Fallback Slack] Post to channel C1: hello (thread: 1.2)" in caplog.text


# --------------------------------------------------------------------------- diagnose_error


class TestDiagnoseError:
    """Tests for the diagnose_error entry point."""

    def _patch_agent(self, responses: list[AIMessage]) -> tuple[Any, ScriptedChatModel]:
        model = ScriptedChatModel(responses=responses)
        graph = build_agent_graph(model, [])

        async def fake_create(_: AgentSettings) -> Any:
            return graph

        return patch.object(orchestrator, "create_atomic_sre", fake_create), model

    def test_returns_diagnosis_and_sends_prompt(self, settings: AgentSettings) -> None:
        """The built prompt is sent and the validated diagnosis returned."""
        patcher, model = self._patch_agent([_ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS)])
        with patcher:
            diagnosis = asyncio.run(diagnose_error("/aws/ecs/shop", "checkout", 30, settings))
        assert diagnosis.summary == VALID_DIAGNOSIS_ARGS["summary"]
        user_msg = model.calls[0][1]
        assert user_msg.type == "human"
        assert "/aws/ecs/shop" in str(user_msg.content)
        assert "checkout" in str(user_msg.content)

    def test_raises_when_no_diagnosis(self, settings: AgentSettings) -> None:
        """A run that ends without a diagnosis raises RuntimeError."""
        patcher, _ = self._patch_agent([AIMessage(content="no idea")])
        with patcher, pytest.raises(RuntimeError, match="structured diagnosis"):
            asyncio.run(diagnose_error("/lg", "svc", config=settings))

    def test_loads_settings_when_config_omitted(self, settings: AgentSettings) -> None:
        """get_settings() is used when no config is passed."""
        patcher, _ = self._patch_agent([_ai_tool_call("ErrorDiagnosis", VALID_DIAGNOSIS_ARGS)])
        with patcher, patch.object(orchestrator, "get_settings", return_value=settings) as gs:
            asyncio.run(diagnose_error("/lg", "svc"))
        gs.assert_called_once_with()
