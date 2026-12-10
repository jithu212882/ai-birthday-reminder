import asyncio
import logging
from typing import Any, Dict

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import LLMRunFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.services.google.tts import GoogleTTSService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

from app.config import settings

logger = logging.getLogger("pipecat_wish_bot")


def validate_pipecat_keys() -> None:
    """Validate required API keys for the Pipecat SmallWebRTC pipeline."""
    deepgram_key = (settings.DEEPGRAM_API_KEY or "").strip().strip('"').strip("'")
    gemini_key = (settings.GEMINI_API_KEY or "").strip().strip('"').strip("'")
    if not deepgram_key:
        raise ValueError("DEEPGRAM_API_KEY is missing in .env")
    if not gemini_key:
        raise ValueError("GEMINI_API_KEY is missing in .env")


async def run_ai_wish_bot(
    webrtc_connection: SmallWebRTCConnection,
    reminder: Dict[str, Any],
) -> None:
    """Run the Pipecat SmallWebRTC voice bot for a specific reminder."""
    validate_pipecat_keys()

    deepgram_key = settings.DEEPGRAM_API_KEY.strip().strip('"').strip("'")
    gemini_key = settings.GEMINI_API_KEY.strip().strip('"').strip("'")
    gemini_model = (settings.GEMINI_MODEL or "").strip().strip('"').strip("'") or "gemini-3-flash-preview"

    title = reminder.get("title") or "Special Occasion"
    category = reminder.get("category") or "General"
    custom_msg = (reminder.get("custom_message") or "").strip()

    system_prompt = (
        f"You are a cheerful voice assistant. The reminder is: {title} ({category}). "
        + (f"Custom note: {custom_msg}. " if custom_msg else "")
        + "Start with a warm, personal 2-3 sentence wish using the name, in a Tamil-English mix. "
        "Keep replies short, then chat briefly if they respond."
    )

    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            vad_analyzer=SileroVADAnalyzer(),
        ),
    )

    stt = DeepgramSTTService(api_key=deepgram_key)

    llm = GoogleLLMService(
        api_key=gemini_key,
        model=gemini_model,
    )

    try:
        tts = GoogleTTSService(
            voice_id="ta-IN-Chirp3-HD-Aoede",
            params=GoogleTTSService.InputParams(language=Language.TA_IN),
        )
    except Exception as exc:
        logger.warning(f"ta-IN Chirp3-HD voice unavailable, falling back to en-IN: {exc}")
        tts = GoogleTTSService(
            voice_id="en-IN-Chirp3-HD-Aoede",
            params=GoogleTTSService.InputParams(language=Language.EN_IN),
        )

    messages = [{"role": "system", "content": system_prompt}]
    context = LLMContext(messages)
    context_aggregator = LLMContextAggregatorPair(context)

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            context_aggregator.user(),
            llm,
            tts,
            transport.output(),
            context_aggregator.assistant(),
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            allow_interruptions=True,
            enable_metrics=True,
            idle_timeout_secs=10,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info(f"SmallWebRTC client connected for reminder {reminder.get('id')}")
        await task.queue_frames([LLMRunFrame()])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info(f"SmallWebRTC client disconnected for reminder {reminder.get('id')}")
        await task.cancel()

    runner = PipelineRunner(handle_sigint=False)
    try:
        await asyncio.wait_for(runner.run(task), timeout=120.0)
    except asyncio.TimeoutError:
        logger.info(f"Pipecat session reached 2-minute limit for reminder {reminder.get('id')}")
        await task.cancel()
