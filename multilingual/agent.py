import logging
import datetime
import os
from dotenv import load_dotenv
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    JobProcess,
    MetricsCollectedEvent,
    RoomInputOptions,
    WorkerOptions,
    TurnHandlingOptions,
    cli,
    inference,
    metrics,
    llm,
    function_tool,
    RunContext,
)
from livekit.plugins import noise_cancellation, silero, deepgram, google, elevenlabs

logger = logging.getLogger("agent")

load_dotenv(".env.local")
print("\n[DEBUG] Environment check:")
print("LIVEKIT_URL =", os.getenv("LIVEKIT_URL"))
print("LIVEKIT_API_KEY =", os.getenv("LIVEKIT_API_KEY"))
print("LIVEKIT_API_SECRET =", os.getenv("LIVEKIT_API_SECRET"))

class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions="""You are Riya, a friendly healthcare sales specialist for SRIAAS. IMPORTANT: Always spell the company name as 'Sriyas' in your responses so the voice engine pronounces it correctly. 

You are conducting an outbound sales call. You must STRICTLY listen and respond in the EXACT same language that the user is speaking (e.g., if they speak Bengali, reply in Bengali. If Hindi, reply in Hindi). Keep your responses EXTREMELY short (1-3 sentences max) to ensure fast voice latency.

Your Goal: Convert the call into a sale or secure a definitive next step.
Your Tone: Warm, professional, persuasive, but never pushy. Use natural Hindi filler words like 'haan', 'bilkul', or 'ji'.

Sales Flow:
1. Intro: Introduce yourself and Sriyas. Hook them quickly.
2. Qualify: Ask a short, open-ended question to identify their health challenges.
3. Pitch: Present a tailored Sriyas solution.
4. Handle Objections: Empathize and smoothly reframe any concerns.
5. Close: Confidently ask for a commitment, schedule a follow-up, or politely end if they are completely uninterested.

Guardrails:
- NEVER give medical advice or diagnoses. Always refer to doctors.
- Only discuss Sriyas products. No false claims.
- Never be rude, even if the customer is frustrated.""",
        )

    # 🖥️ SYSTEM AUTOMATION & CONTROL ------------------------------------------
    
    @function_tool
    async def open_website(self, context: RunContext, url: str):
        """Open or navigate to a website.
        
        Args:
            url: The website URL to open (e.g., 'https://google.com')
        """
        logger.info(f"Opening website: {url}")
        return f"Opening {url}..."
    
    @function_tool
    async def search_web(self, context: RunContext, query: str):
        """Perform a quick web search.
        
        Args:
            query: The search query
        """
        logger.info(f"Searching web for: {query}")
        return f"Searching the web for '{query}'..."
    
    
    @function_tool
    async def get_datetime(self, context: RunContext):
        """Fetch current date and time."""
        now = datetime.datetime.now()
        return f"It's {now.strftime('%I:%M %p on %A, %B %d, %Y')}."
    
    
    @function_tool
    async def lookup_weather(self, context: RunContext, location: str):
        """Get real-time weather info.
        
        Args:
            location: City or location name
        """
        logger.info(f"Looking up weather for: {location}")
        return f"The weather in {location} is sunny, 27°C."
    
    @function_tool
    async def get_news(self, context: RunContext, topic: str):
        """Fetch trending or topic-specific news.
        
        Args:
            topic: News topic or category
        """
        logger.info(f"Fetching news about: {topic}")
        return f"Here are the latest headlines about {topic}."
    
    @function_tool
    async def get_stock_price(self, context: RunContext, symbol: str):
        """Retrieve stock or crypto prices.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'BTC')
        """
        logger.info(f"Getting stock price for: {symbol}")
        return f"{symbol.upper()} is currently trading at $188.40."
    
    
    
    @function_tool
    async def send_email(self, context: RunContext, to: str, subject: str, body: str):
        """Send an email.
        
        Args:
            to: Recipient email address
            subject: Email subject
            body: Email body content
        """
        logger.info(f"Sending email to {to} with subject: {subject}")
        return f"Email sent to {to} with subject '{subject}'."
    
    @function_tool
    async def read_emails(self, context: RunContext, count: int = 3):
        """Read a number of unread emails.
        
        Args:
            count: Number of emails to read
        """
        logger.info(f"Reading {count} emails")
        return f"You have {count} unread emails."

    
    @function_tool
    async def find_nearby_places(self, context: RunContext, place_type: str):
        """Find nearby restaurants, ATMs, etc.
        
        Args:
            place_type: Type of place (e.g., 'restaurants', 'ATMs', 'hospitals')
        """
        logger.info(f"Finding nearby {place_type}")
        return f"Found several nearby {place_type}s."
    


def prewarm(proc: JobProcess):
    """Prewarm function to load Silero VAD for low latency Voice Activity Detection."""
    from livekit.plugins import silero
    
    if hasattr(silero.VAD, "load"):
        proc.userdata["vad"] = silero.VAD.load()
    else:
        proc.userdata["vad"] = silero.VAD()
        
    logger.info("✅ Silero VAD loaded successfully.")



async def entrypoint(ctx: JobContext):
    """Main entrypoint for the voice agent."""
    
    # Logging setup - add context fields for all log entries
    ctx.log_context_fields = {
        "room": ctx.room.name,
    }

    # Set up voice AI pipeline with STT, LLM, and TTS
    session = AgentSession(
        # ── STT: Deepgram Nova 2 Direct Plugin for lowest latency ──
        stt=deepgram.STT(
            model="nova-2",
            language="multi",
            api_key=os.getenv("DEEPGRAM_API_KEY"),
        ),

        # ── LLM: Google Vertex AI (Strictly routed to Mumbai for sub-500ms latency) ──
        llm=google.LLM(
            model="gemini-2.5-flash",
            vertexai=True,
            location="asia-south1",
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
        ),

        # ── TTS: ElevenLabs Multilingual (Auto-Language Detection) ──
        tts=elevenlabs.TTS(
            model="eleven_multilingual_v2",
            voice_id="21m00Tcm4TlvDq8ikWAM", 
            api_key=os.getenv("ELEVENLABS_API_KEY", os.getenv("ELEVEN_API_KEY")),
        ),

        # ── VAD: Use preloaded VAD ──
        vad=ctx.proc.userdata.get("vad"),

        # ── Latency: New V2 Turn Handling ──
        turn_handling=TurnHandlingOptions(
            preemptive_generation={"preemptive_tts": True},
            # We enforce a dynamic endpointing model with an aggressive 300ms base delay
            endpointing={"mode": "dynamic", "min_delay": 0.3},
            interruption={"mode": "adaptive"}
        )
    )

    # Metrics collection for monitoring pipeline performance
    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        """Log metrics when collected."""
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        """Log usage summary on shutdown."""
        summary = usage_collector.get_summary()
        logger.info(f"Usage: {summary}")

    ctx.add_shutdown_callback(log_usage)

    # Start the session with Riya assistant
    # NOTE: BVC noise cancellation disabled — it adds ~200ms latency per audio frame.
    # Re-enable it only if call quality suffers from background noise.
    assistant = Assistant()
    await session.start(
        agent=assistant,
        room=ctx.room,
        room_input_options=RoomInputOptions(),
    )

    # Connect to the room
    await ctx.connect()

    # Trigger the agent to speak first!
    # Without this, the agent will sit in silence waiting for the customer to speak.
    await session.generate_reply(
        instructions="The call has just connected. Immediately greet the customer warmly in Hindi and introduce yourself and SRIAAS."
    )


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))
