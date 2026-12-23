"""Harbor 0.27.0 BaseAgent entrypoint for Team `conflict rồi` (Quang Cường)."""

from __future__ import annotations

import logging
from typing import override

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from conflict_roi import __version__
from conflict_roi.config import HarnessConfig
from conflict_roi.llm import TrajectoryRecorder, VNPTLLMRouter
from conflict_roi.loop import HarnessOrchestrator
from conflict_roi.recon import run_zero_token_recon
from conflict_roi.tools import ToolRegistry, register_core_shell_tools
from conflict_roi.tools.shell import ShellTools

logger = logging.getLogger(__name__)


class ConflictRoiAgent(BaseAgent):
    """Autonomous multi-tier AI Agent Harness for VNPT AI Hackathon 2026 Track 2."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    @override
    def name() -> str:
        return "conflict_roi"

    @override
    def version(self) -> str | None:
        return __version__

    @override
    async def setup(self, environment: BaseEnvironment) -> None:
        """Prepare /app/output directory inside the container (zero external calls)."""
        await environment.exec("mkdir -p /app/output", timeout_sec=15)

    @override
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        conn = self.model_connection
        api_key = conn.api_key or ""
        base_url = conn.resolved_base_url or ""
        if not base_url or not api_key:
            raise ValueError(
                "Missing resolved_base_url or api_key in self.model_connection; "
                "ensure track2 passes .env.team configuration."
            )

        config = HarnessConfig.from_env(fallback_model=conn.model_id or self.model_name)
        recorder = TrajectoryRecorder(self.logs_dir, secrets=[api_key])
        router = VNPTLLMRouter(
            base_url=base_url,
            api_key=api_key,
            config=config,
            recorder=recorder,
        )

        try:
            # Phase 0: Zero-Token Reconnaissance & Read-Only Snapshot
            recon = await run_zero_token_recon(environment)
            recorder.set_metadata(
                mode=recon.mode.value,
                workdir=recon.workdir,
                files_found=len(recon.files),
                baseline_ro_files=len(recon.baseline_hashes),
            )

            # Register tools
            registry = ToolRegistry()
            shell_tools = ShellTools(
                environment,
                max_stdout_chars=config.max_stdout_chars,
                shell_timeout_sec=config.shell_timeout_sec,
                python_timeout_sec=config.python_timeout_sec,
            )
            register_core_shell_tools(registry, shell_tools)

            orchestrator = HarnessOrchestrator(
                config=config,
                router=router,
                recorder=recorder,
                registry=registry,
            )
            await orchestrator.execute(
                instruction=instruction,
                recon=recon,
                context=context,
            )
        finally:
            recorder.flush()
            await router.close()
