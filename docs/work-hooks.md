# Work-mode hooks

Work mode lives in `src/openjarvis/work/` (our code). It works only because
upstream files call into it. Every edit to an upstream file made for work mode
is listed here, so that a merge from upstream does not silently drop one. See
[work-assistant.md](work-assistant.md), section 13, for what work mode does.

Paths are under `src/openjarvis/`; calls are functions of
`openjarvis.work.policy`; tests are in `tests/work/` unless a path is given. A
named test was seen to fail with that call removed.

Also changed, but ours rather than upstream: the work-assistant config template
and the leak-guard test. `README.md` and `CHANGELOG.md` have documentation
edits only. The earlier work-assistant commits also edit upstream
files (`cli/__init__.py`, `connectors/__init__.py`, `tools/git_tool.py`), none
of them work-mode hooks.

## Engine choice, model pinning

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `core/config.py` | `load_config` | records the unresolved config path (`_config_link`) that `work_mode` reads | `test_policy.py::test_dangling_symlink_stops`, `test_policy.py::test_missing_named_file_stops[explicit-default]` |
| `engine/_discovery.py` | `discover_engines` | `probe_keys` | `test_engine_pinning.py::test_discovery_keeps_claude_and_local_only` |
| `engine/_discovery.py` | `discover_engines` | `work_mode`, `engine_allowed` | `test_engine_pinning.py::test_discovery_keeps_claude_and_local_only`, `test_local_only.py::test_exo_is_refused` |
| `work/policy.py` | `pinned_engine` | `require_cloud_model` (a non-Claude model on `cloud` gets the refusal, not the key message) | `test_engine_pinning.py::test_refused_cloud_model_is_not_blamed_on_the_key` |
| `engine/_discovery.py` | `get_engine` | `work_mode`, `pinned_engine` | `test_engine_pinning.py::test_no_substitute_when_claude_is_down`, `test_engine_pinning.py::test_remote_engine_refused_even_when_named` |
| `engine/cloud.py` | `CloudEngine.generate`, `.stream`, `.stream_full` | `require_cloud_model` | `test_cloud_claude_only.py::test_all_request_paths_refuse_non_claude` |
| `engine/cloud.py` | `CloudEngine.list_models` | `work_mode` | `test_cloud_claude_only.py::test_lists_only_claude_including_current_model` |
| `engine/cloud.py` | `_ANTHROPIC_MODELS` | adds `claude-sonnet-5-5` (bug fix, no call) | `test_cloud_claude_only.py::test_lists_only_claude_including_current_model` |
| `server/agent_manager_routes.py` | `_make_lightweight_system` | re-raises `WorkModeError` (no Ollama fallback) | `test_server_paths.py::test_agent_tick_does_not_fall_back` |

## Overwriting a config

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `cli/init_cmd.py` | `init` (`--force`, with or without `--preset`) | `refuse_to_drop_work_mode` | `test_overwrite.py::test_work_config_is_not_overwritten[init]`, `[preset]` |
| `cli/_bootstrap.py` | `write_initial_config` (installer) | `refuse_to_drop_work_mode` | `test_overwrite.py::test_work_config_is_not_overwritten[bootstrap]` |
| `cli/quickstart_cmd.py` | `quickstart --force` | `refuse_to_drop_work_mode` | `test_overwrite.py::test_work_config_is_not_overwritten[quickstart]` |

## Server and CLI

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `cli/serve.py` | `serve` | `prepare_server` | `test_server_paths.py::test_serve_needs_an_api_key` |
| `cli/serve.py` | `_resolve_server_model` | `work_mode` | `test_server_paths.py::test_server_model_is_never_replaced` |
| `cli/serve.py` | `serve`, agent setup | re-raises `WorkModeError` | `test_server_paths.py::test_refused_agent_is_not_replaced_by_the_bare_engine` |
| `cli/chat_cmd.py` | `chat`, agent setup | re-raises `WorkModeError` | `test_server_paths.py::test_refused_agent_is_not_replaced_by_the_bare_engine` |
| `server/routes.py` | `_uses_direct_cloud_router` | `work_mode` | `test_server_paths.py::test_no_direct_cloud_route`, `test_server_paths.py::test_streaming_claude_is_not_sent_to_ollama` |
| `server/routes.py` | `_handle_stream` | `work_mode` (no Ollama fallback) | `test_server_paths.py::test_streaming_claude_is_not_sent_to_ollama` |
| `server/routes.py` | `chat_completions` | `refusal_response` (a refusal is HTTP 400 with an OpenAI-style error body, no stack trace) | `test_server_paths.py::test_refused_model_is_a_clean_400`, `test_server_paths.py::test_refused_model_in_the_agent_path_is_a_clean_400` |
| `cli/_version_check.py` | `check_for_updates` | `work_mode` (no PyPI poll in work mode; fails closed if the setting is unreadable) | `tests/cli/test_version_check.py::test_no_pypi_poll_in_work_mode` |
| `tests/cli/test_version_check.py` | autouse `_clean_env` fixture (test edit, no call) | writes an empty config file: a missing `OPENJARVIS_CONFIG` file is an error under the fail-closed rule, which would skip the poll in every test | `tests/cli/test_version_check.py::TestCheckForUpdates` |
| `server/routes.py` | `list_models` | `listed_claude_model` | `test_model_list.py::test_claude_only_server_lists_claude`, `test_model_list.py::test_claude_is_listed_before_local_models` |

## Refused features, speech, analytics

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `agents/hybrid/_base.py` | `LocalCloudAgent.__init__` | `refuse_in_work_mode` | `test_server_paths.py::test_agents_with_own_provider_clients_are_refused` |
| `agents/openhands.py` | `OpenHandsAgent.__init__` | `refuse_in_work_mode` | `test_server_paths.py::test_agents_with_own_provider_clients_are_refused` |
| `agents/opencode.py` | `OpenCodeAgent.__init__` | `refuse_in_work_mode` | `test_server_paths.py::test_agents_with_own_provider_clients_are_refused` |
| `tools/image_tool.py` | `ImageGenerateTool.execute` | `refuse_in_work_mode` | `test_server_paths.py::test_tools_with_own_provider_clients_are_refused` |
| `tools/audio_tool.py` | `AudioTranscribeTool`, OpenAI provider | `refuse_in_work_mode` | `test_server_paths.py::test_tools_with_own_provider_clients_are_refused` |
| `speech/_discovery.py` | `get_speech_backend` | `work_mode`, `LOCAL_STT` | `test_local_only.py::test_speech_to_text_stays_local` |
| `speech/_tts_discovery.py` | `get_tts_backend` | `work_mode`, `LOCAL_TTS` | `test_local_only.py::test_text_to_speech_stays_local`, `test_local_only.py::test_route_never_builds_configured_remote_voice` |
| `tools/text_to_speech.py` | `TextToSpeechTool.execute` | `work_mode`, `LOCAL_TTS` | `test_local_only.py::test_tts_tool_uses_kokoro_and_drops_foreign_voice` |
| `server/api_routes.py` | `transcribe_speech`, `speech_health` (via new `_check_speech`) | `speech_allowed` | `test_local_only.py::test_route_refuses_remote_transcription` |
| `server/api_routes.py` | `_resolve_tts_backend`, cached backend | `speech_allowed` | `test_local_only.py::test_route_refuses_cached_remote_voice` |
| `server/api_routes.py` | `_resolve_tts_backend`, newly resolved backend | `speech_allowed` | `test_local_only.py::test_route_reads_work_mode_from_server_config` |
| `analytics/identity.py` | `is_analytics_enabled` | `work_mode`, judged by the config in use when the caller passes it | `test_local_only.py::test_analytics_off`, `test_local_only.py::test_analytics_follows_the_config_in_use` |
| `analytics/client.py` | `AnalyticsClient.__init__` | passes `app_config` to `is_analytics_enabled` | `test_local_only.py::test_analytics_follows_the_config_in_use` |
| `server/analytics_routes.py` | `get_identity` | passes the config to `is_analytics_enabled` | `test_local_only.py::test_analytics_follows_the_config_in_use` |
| `server/analytics_routes.py` | `configure_analytics` | passes the config to `is_analytics_enabled` and `AnalyticsClient` | `test_local_only.py::test_analytics_follows_the_config_in_use` |

## Local means this machine

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `engine/ollama.py` | `OllamaEngine.__init__` | `require_local_ollama_host` | `test_local_only.py::test_remote_ollama_cannot_be_built` |
| `engine/ollama.py` | `generate`, `stream`, `stream_full` | `require_local_ollama_model` | `test_local_only.py::test_ollama_cloud_model_is_refused` |
| `engine/ollama.py` | `list_models` | `local_ollama_models` | `test_local_only.py::test_ollama_cloud_models_are_not_listed` |
| `server/cloud_router.py` | `_ollama_host` | `require_local_ollama_host` | `test_local_only.py::test_direct_ollama_stream_stays_local` |
| `server/cloud_router.py` | `stream_local` | `require_local_ollama_model` | `test_local_only.py::test_direct_ollama_stream_stays_local` |
| `server/cloud_router.py` | `list_local_models` | `local_ollama_models`; the host check moved inside its `try` | `test_local_only.py::test_direct_ollama_list_hides_cloud_models` |
| `connectors/embeddings.py` | `OllamaEmbedder.__init__` | `require_local_ollama_host`, `require_local_ollama_model` | `test_local_only.py::test_remote_embedder_is_refused` |
| `tools/storage/embeddings.py` | `OllamaEmbedder.__init__` | `require_local_ollama_host`, `require_local_ollama_model` | `test_local_only.py::test_remote_embedder_is_refused` |

## No proxy for local model services

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `engine/ollama.py` | `OllamaEngine.__init__` | `local_httpx_options` | `test_no_proxy.py::test_engine_ignores_proxy` |
| `engine/_openai_compat.py` | `_OpenAICompatibleEngine.__init__` | `local_httpx_options` | `test_no_proxy.py::test_engine_ignores_proxy` |
| `engine/_http_async.py` | `AsyncHTTPEngineMixin` async client | `local_httpx_options` | `test_no_proxy.py::test_engine_ignores_proxy` |
| `engine/nim.py` | `NIMEngine.__init__`, `stream`, `stream_full` | `local_httpx_options` | `test_no_proxy.py::test_engine_ignores_proxy` |
| `server/cloud_router.py` | `stream_local`, `list_local_models` | `local_httpx_options` | `test_no_proxy.py::test_direct_ollama_calls_ignore_proxy` |
| `server/routes.py` | `pull_model`, `delete_model` | `local_httpx_options` | `test_no_proxy.py::test_model_management_ignores_proxy` |
| `connectors/embeddings.py` | `OllamaEmbedder.is_available`, `.embed` | `local_requests_options` | `test_no_proxy.py::test_embedders_ignore_proxy` |
| `tools/storage/embeddings.py` | `OllamaEmbedder`, embed request | `local_httpx_options` | `test_no_proxy.py::test_embedders_ignore_proxy` |
| `cli/model.py` | `ollama_pull` | `local_httpx_options` | `test_no_proxy.py::test_other_local_model_clients_ignore_proxy` |
| `cli/mine_cmd.py` | `_stats_from_metrics_url`, `_get_json`, `_post_json` | `local_urlopen` | `test_no_proxy.py::test_other_local_model_clients_ignore_proxy` |
| `learning/spec_search/student_runner.py` | `VLLMStudentRunner.__init__` | `local_httpx_options` | `test_no_proxy.py::test_other_local_model_clients_ignore_proxy` |
| `cli/config_cmd.py` | `_probe_engine_host` | `local_httpx_options` | `test_no_proxy.py::test_config_host_probe_ignores_proxy` |
| `cli/init_cmd.py` | `init`, `--host` probe | `local_httpx_options` | `test_no_proxy.py::test_init_host_probe_ignores_proxy` |

## Other fixes (no call into the harness)

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `security/capabilities.py` | `DEFAULT_TOOL_CAPABILITIES` | adds `save_mail_draft` | `tests/security/test_capabilities.py::TestCapabilityPolicy::test_every_registered_builtin_has_an_explicit_inventory_entry` |

## Approval gate

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `tools/mcp_adapter.py` | `MCPToolAdapter.__init__`, `MCPToolProvider.__init__` | `server` argument/attribute (provenance for the free list; no call) | `test_free_list.py::test_loader_tags_server_name` |
| `mcp/loader.py` | `load_mcp_tools_from_config` | `MCPToolProvider(client, server=name)` | `test_free_list.py::test_every_mcp_build_site_passes_server[mcp/loader.py]`, `test_free_list.py::test_loader_tags_server_name` |
| `system/builder.py` | MCP tool build | `MCPToolProvider(client, server=name)` | `test_free_list.py::test_every_mcp_build_site_passes_server[system/builder.py]` |
| `server/agent_manager_routes.py` | MCP tool build | `MCPToolProvider(client, server=name)` | `test_free_list.py::test_every_mcp_build_site_passes_server[server/agent_manager_routes.py]` |
| `tools/work_assistant_tools.py` | `TRELLO_READ_TOOLS` | imported from `work/free_list.py` (list moved, no logic) | `test_free_list.py::test_trello_read_list_is_the_work_tools_one` |
| `tools/_stubs.py` | module bottom | `from openjarvis.work import gate as work_gate` (after `BaseTool` is defined, so either module imports first) | `test_gate.py::test_module_imports_alone` |
| `tools/_stubs.py` | `ToolExecutor.__init__` | `work_gate.check_tools` (duplicate names refused; tools registered for later lookup) | `test_gate.py::test_duplicate_names_rejected_in_work_mode`, `test_gate.py::test_live_registry_does_not_keep_tools_alive` |
| `tools/_stubs.py` | `ToolExecutor.execute`, after the taint check | `work_gate.check` (with the executor's default timeout, so the card shows the timeout the run uses); returns its result (queued, rejected, still waiting) without running | `test_gate.py::test_unattended_call_queues_and_returns`, `test_gate.py::test_waiting_call_reports_denial`, `test_gate.py::test_unreadable_setting_raises`, `test_gate.py::test_card_timeout_is_the_executor_timeout`, `test_gate.py::test_tool_thread_never_waits` |
| `tools/_stubs.py` | `ToolExecutor.execute` | runs the claimed, stored arguments (`params = approval.args`) | `test_gate.py::test_runs_stored_args_not_live_params` |
| `tools/_stubs.py` | `ToolExecutor.execute`, confirmation | skipped for an approved call (`approval is None and ...`; the click is the confirmation) | `test_gate.py::test_approved_call_skips_confirm` |
| `tools/_stubs.py` | `ToolExecutor.execute`, before submit | `timed_out = False` | `test_gate.py::test_waiting_call_runs_once_after_approve` |
| `tools/_stubs.py` | `ToolExecutor.execute`, `TimeoutError` branch | `timed_out = True` | `test_gate.py::test_timeout_records_unknown` |
| `tools/_stubs.py` | `ToolExecutor.execute`, right after the run | `work_gate.finish` (records the outcome before any later line can raise) | `test_gate.py::test_waiting_call_runs_once_after_approve`, `test_gate.py::test_capacity_exhausted_records_not_run`, `test_gate.py::test_non_result_return_still_records_outcome` |
| `mcp/server.py` | `MCPServer._handle_tools_call` | re-raises `WorkModeError` (not an MCP error result) | `test_gate.py::test_mcp_server_does_not_swallow_work_mode_error` |
| `server/agent_manager_routes.py` | `_stream_managed_agent`, tool loop | re-raises `WorkModeError` (not a tool error message) | `test_gate.py::test_sse_tool_loop_does_not_swallow_work_mode_error` |
| `server/approval_routes.py` | module imports | imports `work.routes`, `work.runner`; drops `STATUS_APPROVED`, `STATUS_DENIED`, `HTTPException` (now unused) | `test_approval_routes_work.py::test_pending_lists_both_stores`, `test_approval_routes_work.py::test_upstream_double_approve_is_409` |
| `server/approval_routes.py` | `list_pending_approvals` | appends `work.runner.pending()` (`w-` items; empty with work mode off, see `test_approval_routes_work.py::test_work_off_lists_only_upstream`) | `test_approval_routes_work.py::test_pending_lists_both_stores` |
| `server/approval_routes.py` | `approve_action` | `work.routes.decide` (always: only a pending, unexpired item moves, once; 409 otherwise, 503 when the DB is busy; `w-` ids go to the work store) | `test_approval_routes_work.py::test_upstream_double_approve_is_409`, `test_approval_routes_work.py::test_approve_runs_once_from_stored_content` |
| `server/approval_routes.py` | `deny_action` | `work.routes.decide` (same guard) | `test_approval_routes_work.py::test_upstream_deny_after_approve_is_409`, `test_approval_routes_work.py::test_approve_after_deny_changes_nothing` |
| `server/api_routes.py` | `include_all_routes`, after the approval router | imports `work.routes` and calls `mount` (work mode only: `GET /v1/approvals/{id}` status route and a sweep that runs items approved before a restart) | `test_approval_routes_work.py::test_status_route_shows_result`, `test_approval_routes_work.py::test_approved_item_runs_after_restart` |
| `server/routes.py` | module imports | `from openjarvis.work import gate as work_gate` | `test_terminal_and_chat.py::test_server_chat_waits` |
| `server/routes.py` | `_handle_agent`, around the traced and plain agent run | `work_gate.chat_scope(agent, model, _get_agent_model_lock)` replaces `_get_agent_model_lock(agent)` (work mode, no model override: no lock, and a gated call waits for its click; work mode off or an override: the upstream lock) | `test_terminal_and_chat.py::test_server_chat_waits`, `test_terminal_and_chat.py::test_server_chat_wait_holds_no_agent_lock`, `test_terminal_and_chat.py::test_model_override_chat_does_not_wait`, `test_terminal_and_chat.py::test_work_off_chat_scope_is_upstream_lock` |
| `tools/git_tool.py` | `_run_git` | `git_read_command` (work mode: `git status`, `git diff` and `git log` ignore repository settings that start programs, and are refused when the repository's work tree is elsewhere or the repository covers the OpenJarvis folder; other git commands unchanged) | `test_git_hardening.py::test_work_mode_git_reads_start_no_repo_program`, `test_git_hardening.py::test_work_tree_elsewhere_is_refused`, `test_git_hardening.py::test_repo_covering_the_openjarvis_folder_is_refused`, `test_git_hardening.py::test_status_does_not_enter_submodules` (`test_git_hardening.py::test_work_mode_leaves_other_git_commands_alone` shows other commands unchanged) |
| `tools/git_tool.py` | `GitStatusTool.execute`, `GitDiffTool.execute`, `GitLogTool.execute` | `rust_git` (work mode skips the Rust git path, which runs plain git, for the hardened one above) | `test_git_hardening.py::test_work_mode_git_reads_start_no_repo_program` |
| `tools/git_tool.py` | `GitStatusTool.execute`, `GitDiffTool.execute`, `GitLogTool.execute` | re-raise `WorkModeError` (not a tool error) | `test_git_hardening.py::test_unreadable_setting_is_not_turned_into_a_tool_error`, `test_git_hardening.py::test_git_log_does_not_swallow_work_mode_error` |

Not hooked: `workflow/engine.py` (`_execute_node` for every node type, and the
parallel stage) turns a `WorkModeError` into a failed step; the workflow then
stops, with no fallback. If an approved call's outcome is lost (the process
exits mid-run, or the tool runner is already shut down), the card reads
`unknown` once its timeout plus 60 s has passed; it is never run again.

## Secrets and proactive approvals

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `security/file_policy.py` | `is_sensitive_file` (lazy import) | `is_work_secret` (work mode: the config file, keys, tokens and databases under the config dir, the vault key, the MCP servers file and this process's own files are refused, through any link, alias or hard link) | `test_secrets.py::test_work_db_and_secrets_refused`, `test_secrets.py::test_named_secret_files_refused`, `test_secrets.py::test_link_to_a_secret_is_refused`, `test_secrets.py::test_secret_that_is_a_link_elsewhere_refused`, `test_secrets.py::test_other_name_for_the_same_folder_refused`, `test_secrets.py::test_hard_link_to_a_secret_refused` |
| `tools/proactive_tools.py` | `ExecutePendingActionsTool.execute` | `refuse_all_pending` (work mode: an empty `action_ids` runs nothing) | `test_secrets.py::test_execute_pending_needs_ids_in_work_mode` |
| `tools/proactive_tools.py` | `parse_approval_response` | `work_mode` (typed approvals do nothing in work mode) | `test_secrets.py::test_typed_parser_is_inert_in_work_mode` |
| `agents/proactive_agent.py` | `ProactiveAgent.run`, routing | `auto_approve_allowed` (work mode: no trivial-tier or `always_approve` auto-approval; `always_deny` still skips) | `test_secrets.py::test_proactive_trivial_tier_not_auto_approved_in_work_mode`, `test_secrets.py::test_always_rule_ignored_in_work_mode` |

## Agent runs and channel replies

Work mode answers an inbound message (ack, reply or agent run) only from a
sender listed in `[work] reply_senders` as `"<channel>:<sender id>"` (matched
trimmed and case-insensitive), only in a direct (1:1) conversation, and never on
mail (`email`, `gmail`): a From header is not an authenticated sender. Others
are ignored and logged with a short hash. Residual risk: an SMS sender
(Twilio) can be spoofed at the carrier level, so a listed number is trusted only
as far as the phone network is. Any tool action a reply triggers still goes
through the approval gate.

An agent's own "may I run" check (`security/runtime.py`
`authorize_secured_operation`, operation `agent_run`) is free in work mode
(`work/free_list.py` `FREE_OPERATIONS`, exact class): it only returns
"authorized". So a claude_code run needs exactly one click and an rlm run none
(each REPL step and tool call is still gated). Other operation names guard a
real action and stay gated (`test_runs_and_replies.py::test_agent_run_check_is_free_other_operations_gated`).

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `agents/claude_code.py` | `ClaudeCodeAgent.run`, first line | `work.gate.approve_agent_run` (one click approves the whole unobserved run; it starts only in the waiting caller) | `test_runs_and_replies.py::test_claude_code_run_needs_a_click` |
| `agents/claude_code.py` | `ClaudeCodeAgent.run`, `subprocess.run` | `env=agent_run_env(started=run_id)` (no `OPENJARVIS_API_KEY` or server API key; records the run as started) | `test_runs_and_replies.py::test_claude_code_run_gets_no_access_key`, `test_runs_and_replies.py::test_claude_code_setup_failure_is_not_recorded_as_started` |
| `agents/claude_code.py` | `ClaudeCodeAgent._ensure_runner`, `npm install` | `env=agent_run_env()` | `test_runs_and_replies.py::test_runner_install_gets_no_access_key` |
| `server/channel_bridge.py` | `ChannelBridge.handle_incoming`, first line | `reply_allowed` (before commands and chat; covers the Twilio, SendBlue and WhatsApp webhooks; BlueBubbles is checked by `bluebubbles_reply_allowed` below) | `test_runs_and_replies.py::test_unlisted_sender_gets_no_reply` |
| `channels/slack_daemon.py` | `handle_dm` | `reply_allowed(..., direct=channel_type == "im")` (before the ack) | `test_runs_and_replies.py::test_slack_dm_checks_sender_and_dm` |
| `channels/imessage_daemon.py` | `poll_new_messages` | selects the sender (`handle.id`) of each message | `test_runs_and_replies.py::test_imessage_daemon_answers_only_the_listed_contact` |
| `channels/imessage_daemon.py` | `run_daemon` | `imessage_reply_allowed` (sender is the chat's own contact and listed; covers the server bind route and `jarvis channels imessage-start`) | `test_runs_and_replies.py::test_imessage_daemon_answers_only_the_listed_contact` |
| `server/webhook_routes.py` | `_handle_twilio`, first line | `reply_allowed` (before the ack and the direct agent fallback) | `test_runs_and_replies.py::test_twilio_and_sendblue_send_no_ack_to_unlisted` |
| `server/webhook_routes.py` | `bluebubbles_incoming` | `bluebubbles_reply_allowed` (1:1 chats only, by chat guid; before the agent runs) | `test_runs_and_replies.py::test_bluebubbles_group_chat_runs_nothing` |
| `server/webhook_routes.py` | `_handle_and_reply` (SendBlue) | `reply_allowed` (before the acks) | `test_runs_and_replies.py::test_twilio_and_sendblue_send_no_ack_to_unlisted` |
| `system/core.py` | `JarvisSystem.wire_channel`, `_on_channel_message` | `message_reply_allowed` (direct chats only: Slack `D…`, Telegram private chats, WhatsApp 1:1; Discord and unknown channels refused) | `test_runs_and_replies.py::test_system_and_channel_agent_check_sender` |
| `agents/channel_agent.py` | `ChannelAgent._handle_message` | `message_reply_allowed` (before the background run) | `test_runs_and_replies.py::test_system_and_channel_agent_check_sender` |

## Setup and start

`jarvis work start` runs the server and opens `/#ojw=<one-time token>`; the
page trades the token once, within 5 minutes, for the access key. The route
exists only when work mode is on and `start` launched the server.

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `server/app.py` | `create_app`, before the static mount | `work.start.mount_bootstrap` (adds the one-shot `POST /work-auth/exchange`; a no-op unless work mode is on, an access key is set and `start` passed a token hash) | `test_bootstrap_route.py::test_create_app_mounts_bootstrap_hook` (off: `test_bootstrap_route.py::test_exchange_not_mounted_when_off`) |
| `frontend/src/main.tsx` (repository path) | pre-render, after `initApiBase` | `consumeBootstrapToken` from `frontend/src/work/bootstrap.ts` (a no-op without the `#ojw=` hash) | `test_bootstrap_route.py::test_main_tsx_calls_bootstrap`, `frontend/src/work/bootstrap.test.ts` |

## Sources

Each work source is `off`, `read` or `propose` in `work-sources.toml`. Mail,
Drive and Claude sessions connectors are refused while their source is off;
other connectors are refused in work mode. Trello writes and
`save_mail_draft` are offered only for a source set to `propose`, and the
Claude sessions folder is unreadable while that source is off. With work mode
off none of these hooks act.

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `connectors/sync_engine.py` | `SyncEngine.sync`, after `connector_id` is read | `work.sources.sync_allowed` (raises `SourceOffError` before any checkpoint write; an invalid sources file raises `WorkModeError`) | `test_source_modes.py::test_sync_refused_when_off`, `test_source_modes.py::test_unmapped_connectors_refused_in_work_mode`, `test_source_modes.py::test_invalid_file_stops_sync`, `test_source_modes.py::test_unreadable_work_setting_stops_sync` (off: `test_source_modes.py::test_unmapped_connectors_sync_when_work_off`) |
| `tools/digest_collect.py` | `DigestCollectTool.execute`, first lines of the source loop | `work.sources.source_enabled` (an off source, or a connector that is no work source, is skipped with `Connector '<id>' is off`) | `test_source_modes.py::test_digest_collect_skips_off_source`, `test_source_modes.py::test_digest_collect_skips_unmapped_in_work_mode` (off: `test_source_modes.py::test_digest_collect_work_off_unchanged`) |
| `tools/work_assistant_tools.py` | `build_work_tools` | `work.sources.trello_off()` drops the Trello server entry (even one left in the config by hand); in work mode and interactive only, `proposes("trello")` before loading the Trello writes and `proposes("mail")` before adding `save_mail_draft` (a source on `read` gets no write tools). The gate (`work/gate.py`, ours) also refuses every `mcp:trello:*` tool while Trello is off, without queueing it | `test_source_switch.py::test_terminal_tools_follow_modes`, `test_source_drift.py::test_terminal_has_no_trello_tools_when_off`, `test_source_drift.py::test_trello_off_refused_at_gate` (off: `test_source_switch.py::test_terminal_tools_work_off_unchanged`, `test_source_drift.py::test_trello_tools_run_with_work_off`) |
| `security/file_policy.py` | `is_sensitive_file` (existing `is_work_secret` hook) | `is_work_secret` also refuses the Claude sessions folder (`~/.claude/projects`) while `claude_sessions` is off | `test_source_switch.py::test_off_sessions_not_readable` (off: `test_source_switch.py::test_sessions_readable_with_work_off`) |
| `tools/knowledge_search.py` | `KnowledgeSearchTool.execute`, after retrieval | `work.sources.searchable` (work mode: only results from sources that are on, plus `upload`) | `test_source_drift.py::test_search_skips_off_and_other_sources` (off: `test_source_drift.py::test_search_unchanged_with_work_off`) |

## Google sign-in

In work mode a Google consent URL asks only for read-only scopes
(`consent_scopes`: `calendar` and `gmail.modify` become their `.readonly`
forms, anything not read-only is dropped), and the Gmail channel, which needs
`gmail.modify` to send, is refused. The granted `scope` is saved with the token
(data only, also with work mode off) so doctor can warn about a broad one.
Strava, Spotify and other providers are unchanged. With work mode off the
scopes are unchanged.

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `connectors/oauth.py` | `build_google_auth_url` (every connector's `auth_url()`) | `consent_scopes` | `test_google_scopes.py::test_auth_url_is_read_only` |
| `connectors/oauth.py` | `run_connector_oauth` | `consent_scopes`, plus the `scope` payload key | `test_google_scopes.py::test_connector_oauth_is_read_only`, `test_google_scopes.py::test_granted_scope_saved` |
| `server/connectors_router.py` | `oauth_start` | `consent_scopes` | `test_google_scopes.py::test_router_oauth_start_is_read_only` (off: `test_google_scopes.py::test_router_oauth_start_work_off_unchanged`) |
| `server/connectors_router.py` | `oauth_callback` | `scope` payload key | `test_google_scopes.py::test_granted_scope_saved_by_router` |
| `channels/gmail.py` | `GmailChannel.connect`, first line | `refuse_in_work_mode("gmail channel", "needs permission to send and change your mail")` | `test_google_scopes.py::test_gmail_channel_refused_in_work_mode` (off: `test_google_scopes.py::test_gmail_channel_work_off_passes_guard`) |
| `channels/email_channel.py` | `EmailChannel.connect`, first line | `refuse_in_work_mode("email channel", "reads your mail outside the source switches")` | `test_source_drift.py::test_email_channel_refused_in_work_mode` (off: `test_source_drift.py::test_email_channel_unchanged_with_work_off`) |

## Work page

Task changes made through the upstream task routes are logged to the work
activity feed when the task belongs to the Work Assistant agent (`who` is
`user`). `task_event` returns its argument unchanged and does nothing with
work mode off.

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `server/agent_manager_routes.py` | `create_task` (and the module-top `from openjarvis.work import tasks as work_tasks`) | `work.tasks.task_event(..., "added")` on the created task | `test_work_state_route.py::test_task_route_hooks_log_user_activity` (off: `test_work_state_route.py::test_task_route_hooks_noop_when_off`) |
| `server/agent_manager_routes.py` | `update_task` | `work.tasks.task_event(..., "changed")` on the updated task | `test_work_state_route.py::test_task_route_hooks_log_user_activity` |
| `server/agent_manager_routes.py` | `delete_task` | `work.tasks.task_event(..., "deleted")` on the task id, before the row is deleted | `test_work_state_route.py::test_task_route_hooks_log_user_activity` |
| `tools/__init__.py` | `_BUILTIN_TOOL_MODULES` | adds `"work_tasks"` (registers `work_task_list`, `work_task_add`, `work_task_update` from `tools/work_tasks.py`; they refuse with work mode off) | `test_task_tools.py::test_task_tools_module_is_registered` (off: `test_task_tools.py::test_task_tools_refuse_when_work_off`) |
| `security/capabilities.py` | `DEFAULT_TOOL_CAPABILITIES` | inventory rows `work_task_list: MEMORY_READ`, `work_task_add` and `work_task_update: MEMORY_WRITE` | `tests/security/test_capabilities.py::TestCapabilityPolicy::test_every_registered_builtin_has_an_explicit_inventory_entry` |
| `frontend/src/App.tsx` (repository path) | routes | `<Route path="work" element={<WorkPage />} />` (the page shows "Work mode is off." with work mode off) | `frontend/src/work/WorkPage.test.tsx::hooks present` |
| `frontend/src/components/Sidebar/Sidebar.tsx` (repository path) | `Sidebar` | `useWorkNav()` appends the Work entry to `navItems`; it returns null (entry hidden) unless work mode is on | `frontend/src/work/WorkPage.test.tsx::hooks present` |
| `frontend/src/components/Chat/ChatArea.tsx` (repository path) | `ChatArea`, after the streaming dots | `<ChatApprovalCards />` from `frontend/src/work/ChatApprovalCards.tsx`; it renders nothing and never polls unless work mode is on and the current chat is streaming, then shows only the items the gate is waiting on | `frontend/src/work/ChatApprovalCards.test.tsx::ChatArea hook present` (off: `chat cards render nothing when work is off`) |

## Daily help

Ask on the Work page opens chat with a prefilled draft; nothing is sent until the user presses Send.

| File | Function | What it calls | Covering test |
|---|---|---|---|
| `frontend/src/components/Chat/InputArea.tsx` (repository path) | `InputArea` | `useWorkDraft(setInput);` from `frontend/src/work/useWorkDraft.ts`; fills the chat input from a `workDraft` string in navigation state (set only by Ask on the Work page), then clears it; does nothing without one. The user still presses Send | `tests/work/test_frontend_hooks.py::test_input_area_calls_work_draft`, `frontend/src/work/brief.test.tsx::useWorkDraft` (nothing without a draft: `ignores`) |

## Updating from upstream

1. Fetch upstream and merge it into a new branch of the fork, in its own
   worktree:

   ```bash
   git fetch upstream && git fetch origin
   git worktree add ../OpenJarvis-core-update -b chore/core-update origin/main
   cd ../OpenJarvis-core-update
   git merge upstream/main
   ```

2. Resolve conflicts keeping every call in the table above.
3. Run the tests, including the hook tests, with a throwaway `HOME`, no API keys
   and outbound network blocked (macOS). A test run with your real environment
   can send private data to a provider.

   ```bash
   S=$(mktemp -d)
   printf '%s' '(version 1)(allow default)(deny network-outbound)(allow network-outbound (remote ip "localhost:*"))(allow network-outbound (remote unix-socket))' > "$S/nonet.sb"
   env -i HOME="$S" PATH="$PATH" TMPDIR="${TMPDIR:-$S}" LANG=en_US.UTF-8 PYTHONPATH="$PWD/src" \
     NIM_HOST=http://127.0.0.1:9 GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid \
     GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid \
     sandbox-exec -f "$S/nonet.sb" ~/.openjarvis/.venv-wa/bin/python -m pytest \
     tests/connectors tests/tools tests/recipes tests/scripts tests/core tests/mcp \
     tests/security tests/engine tests/agents tests/cli tests/server tests/speech \
     tests/analytics tests/work tests/test_no_work_content_committed.py \
     --continue-on-collection-errors -q -p no:cacheprovider
   ```

4. Look for new upstream code that the hooks cannot know about: new engines,
   new code that overwrites `config.toml`, and new places that build a provider
   or HTTP client
   (`git diff HEAD^1 -- src | grep -nE "OpenAI\(|Anthropic\(|genai\.Client|httpx\.|requests\.|urlopen"`).
5. If upstream changed Rust code, rebuild the native extension (see
   [work-assistant.md](work-assistant.md), section 8).
6. Push the branch to the fork and open a pull request into the fork's `main`.

## Connector bug fixes (always on, also outside work mode)

| File | Function | Change | Covering test |
|---|---|---|---|
| `connectors/gdrive.py` | `GDriveConnector.sync`, new `_modified` | `timestamp` from `modifiedTime`; a file with no usable time is skipped; paging stops at the first file older than `since` (no export, no further pages) | `test_gdrive.py::test_document_timestamp_is_modified_time`, `test_gdrive.py::test_sync_stops_at_since_and_skips_old_exports`, `test_gdrive.py::test_missing_modified_time_is_skipped_not_stop`, `test_work_status.py::test_status_drive_lists_newest_first` |
| `connectors/claude_sessions.py` | `ClaudeSessionsConnector.__init__`, new `ALWAYS_EXCLUDE` | skips claude-mem observer project dirs | `test_claude_sessions.py::test_claude_mem_observer_sessions_excluded` |
