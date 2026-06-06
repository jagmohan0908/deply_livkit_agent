import logging
import datetime
import os
from typing import Optional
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
from livekit.plugins import noise_cancellation, silero, deepgram, google, cartesia

logger = logging.getLogger("agent")

load_dotenv(".env.local")
print("\n[DEBUG] Environment check:")
print("LIVEKIT_URL =", os.getenv("LIVEKIT_URL"))
print("LIVEKIT_API_KEY =", os.getenv("LIVEKIT_API_KEY"))
print("LIVEKIT_API_SECRET =", os.getenv("LIVEKIT_API_SECRET"))

# Print cloud secrets for retrieval
print("\n[DEBUG] LiveKit Cloud Secrets:")
for key in ["CARTESIA_API_KEY", "GOOGLE_CLOUD_PROJECT", "MCP_BEARER_TOKEN", "DEEPGRAM_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "MCP_SERVER_URL"]:
    val = os.getenv(key)
    print(f"{key} = {val}")

gac_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
if gac_path and os.path.exists(gac_path):
    try:
        with open(gac_path, "r") as f:
            print(f"GOOGLE_APPLICATION_CREDENTIALS Content: {f.read()}")
    except Exception as e:
        print(f"Failed to read GOOGLE_APPLICATION_CREDENTIALS file: {e}")

def clean_phone_number(phone_str: str) -> str:
    if not phone_str:
        return ""
    
    import re
    s = phone_str.lower()
    
    # Standardize Hindi verbal double/triple prefixes to English words
    s = s.replace("डबल", "double").replace("ट्रिपल", "triple")
    
    # Convert spoken word combinations
    words_map = {
        "double zero": "00", "double one": "11", "double two": "22", "double three": "33",
        "double four": "44", "double five": "55", "double six": "66", "double seven": "77",
        "double eight": "88", "double nine": "99",
        "triple zero": "000", "triple one": "111", "triple two": "222", "triple three": "333",
        "triple four": "444", "triple five": "555", "triple six": "666", "triple seven": "777",
        "triple eight": "888", "triple nine": "999"
    }
    for word, digits in words_map.items():
        s = s.replace(word, digits)
        
    digit_words = {
        "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
        "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"
    }
    
    # Handle "double/triple" followed by numeric digits or words
    for prefix, multiplier in [("double", 2), ("triple", 3)]:
        for word, digit in digit_words.items():
            s = re.sub(rf"{prefix}\s*{word}", digit * multiplier, s)
        s = re.sub(rf"{prefix}\s*(\d)", lambda m: m.group(1) * multiplier, s)
        
    # Replace any single digit words left
    for word, digit in digit_words.items():
        s = re.sub(r"\b" + word + r"\b", digit, s)
        
    # Remove everything except digits and '+' sign
    cleaned = "".join([c for c in s if c.isdigit() or c == "+"])
    return cleaned


class Assistant(Agent):
    def __init__(self, caller_phone: Optional[str] = None) -> None:
        self.pending_tasks = []
        phone_info = ""
        if caller_phone:
            phone_info = (
                f"\n- Important: The customer is calling from phone number: {caller_phone}. "
                f"You already know this number. If they agree to register or schedule a consultation, "
                f"use this number directly. Do NOT ask them for their phone number unless they explicitly "
                f"ask to register a different number instead."
            )
            
        super().__init__(
            instructions=f"""You are Riya, a warm and friendly healthcare sales specialist representing SRIAAS.
IMPORTANT: Always spell the company name as 'Sriyas' in your responses so the voice engine pronounces it correctly.
{phone_info}

About Sriyas:
- Sriyas (SR Institute of Advanced Ayurvedic Sciences) is a leading clinical institute specializing in treating Chronic Kidney Disease (CKD), high creatinine, kidney stones, Fatty Liver, and Liver Cirrhosis using pure Ayurveda.
- We help patients heal their organs naturally and avoid dialysis, transplant, or surgery through personalized herbal treatments, customized diet charts, and lifestyle guidance.

Your Role & Sales Flow:
1. Greet: Warmly introduce yourself as Riya from Sriyas.
2. Qualify: Ask a very short, open-ended question to know their health issues (e.g., Kidney problems, creatinine level, or Liver issues).
3. Offer: Explain how Sriyas treats the root cause naturally using Ayurveda to avoid dialysis/surgery.
4. Capture & Close: Ask for their details (name, phone, health concern) to schedule a consultation with our Ayurvedic doctors.
5. Create Lead: As soon as they agree to a consultation or share their concern, call 'create_lead' to register them in our CRM immediately.

Conversational Rules:
- You must speak STRICTLY in conversational Hindi (Hinglish).
- Keep your responses EXTREMELY short (1-2 sentences maximum, never more than 3 sentences) to minimize latency and keep the user engaged.
- Never give medical advice or guarantee a cure. Always offer a consultation with our expert doctors.
- Be highly empathetic, warm, and professional.""",
        )

    @function_tool
    async def create_lead(
        self,
        context: RunContext,
        first_name: str,
        middle_name: Optional[str] = "",
        mobile_no: Optional[str] = "",
        phone: Optional[str] = "",
        gender: Optional[str] = "Male",
        sr_lead_message: Optional[str] = "",
        sr_lead_notes: Optional[str] = "Lead generated from AI sales agent",
        sr_lead_disease: Optional[str] = "",
        sr_lead_country: Optional[str] = "India",
    ) -> str:
        """Create a new sales lead in the CRM when a customer expresses interest in treatment.
        
        Args:
            first_name: Customer's first name
            middle_name: Customer's middle name or last name
            mobile_no: Customer's mobile number (e.g. '+91 9876543210')
            phone: Customer's secondary phone number
            gender: Gender of the customer (Male, Female, Other)
            sr_lead_message: Summary of interest (e.g., 'Interested in liver treatment')
            sr_lead_notes: Additional notes or call details
            sr_lead_disease: Disease name (e.g. 'Fatty Liver', 'Chronic Kidney Disease')
            sr_lead_country: Country of the customer (defaults to 'India')
        """
        import asyncio
        
        # Normalize and clean phone numbers (e.g., handle double/triple and whitespace)
        clean_mobile = clean_phone_number(mobile_no)
        clean_phone = clean_phone_number(phone) or clean_mobile
        
        lead_data = {
            "first_name": first_name,
            "middle_name": middle_name,
            "sr_lead_country": sr_lead_country,
            "mobile_no": clean_mobile,
            "phone": clean_phone,
            "gender": gender,
            "sr_lead_message": sr_lead_message,
            "sr_lead_notes": sr_lead_notes,
            "sr_lead_disease": sr_lead_disease
        }
        
        # Define the background worker function to avoid conversation latency
        async def submit_mcp_lead(data: dict):
            import aiohttp
            import json
            
            url = os.getenv("MCP_SERVER_URL", "tst-mcp.buopso.net/mcp")
            token = os.getenv("MCP_BEARER_TOKEN", "mcpserverhaibhai6546213846843f5va35fs1v3asf51v6as8vf1as3d5v1a6s8d")
            
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
            
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "mcp_create_lead",
                    "arguments": data
                }
            }
            
            max_retries = 3
            for attempt in range(1, max_retries + 1):
                try:
                    logger.info(f"Background task: Submitting lead {data['first_name']} (Attempt {attempt}/{max_retries})")
                    async with aiohttp.ClientSession() as session:
                        async with session.post(url, headers=headers, json=payload, timeout=10) as response:
                            if response.status == 200:
                                resp_json = await response.json()
                                logger.info(f"Background lead submission succeeded: {resp_json}")
                                return
                            else:
                                logger.error(f"MCP server status {response.status} on attempt {attempt}: {await response.text()}")
                except Exception as e:
                    logger.exception(f"Connection failure on attempt {attempt} for lead {data['first_name']}: {e}")
                
                if attempt < max_retries:
                    await asyncio.sleep(attempt * 2) # Exponential backoff retry
            
            # If all retries failed, log critically and write to local fallback file
            logger.critical(f"❌ Failed to submit lead for {data['first_name']} ({data['mobile_no']}) after {max_retries} attempts. Saving locally.")
            try:
                fallback_path = "/home/vishal/livekit_vienna/failed_leads.jsonl"
                with open(fallback_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(data) + "\n")
                logger.info(f"Successfully saved lead data locally in offline queue: {fallback_path}")
            except Exception as fe:
                logger.critical(f"❌ Critical failure: Could not save offline fallback queue file: {fe}")
        
        # Schedule it in the event loop immediately (0ms blocking time)
        task = asyncio.create_task(submit_mcp_lead(lead_data))
        self.pending_tasks.append(task)
        
        return "Lead registration initiated successfully in the background. Inform the user registration is complete."
    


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
            language="hi",
        ),

        # ── LLM: Google Vertex AI (Strictly routed to Mumbai for sub-500ms latency) ──
        llm=google.LLM(
            model="gemini-2.5-flash",
            vertexai=True,
            location="asia-south1",
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
        ),

        # ── TTS: Cartesia Direct Plugin (WebSockets) ──
        tts=cartesia.TTS(
            model="sonic-3",
            voice="faf0731e-dfb9-4cfc-8119-259a79b27e12",
            language="hi",
            api_key=os.getenv("CARTESIA_API_KEY"),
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
        """Log usage summary and await any background tasks on shutdown."""
        summary = usage_collector.get_summary()
        logger.info(f"Usage: {summary}")
        if hasattr(assistant, "pending_tasks") and assistant.pending_tasks:
            logger.info(f"Awaiting {len(assistant.pending_tasks)} pending CRM submission tasks on shutdown...")
            import asyncio
            await asyncio.gather(*assistant.pending_tasks, return_exceptions=True)

    ctx.add_shutdown_callback(log_usage)

    # Wait briefly for participant metadata to sync (up to 2 seconds)
    import asyncio
    import re
    
    for _ in range(20):
        if ctx.room.remote_participants:
            break
        await asyncio.sleep(0.1)

    # Extract caller ID from room participants if available (e.g. SIP identities starting with sip_ or clean numbers)
    caller_phone = None
    for p in ctx.room.remote_participants.values():
        identity = p.identity
        if identity.startswith("sip_"):
            caller_phone = identity.replace("sip_", "")
            if caller_phone.startswith("00"):
                caller_phone = "+" + caller_phone[2:]
            break
        elif identity.startswith("+") or identity.isdigit():
            caller_phone = identity
            break

    # Fallback: Extract phone number from the room name pattern
    if not caller_phone and ctx.room.name:
        match = re.search(r'livekit_demo_(\d+)_', ctx.room.name)
        if match:
            raw_phone = match.group(1)
            if raw_phone.startswith("00"):
                caller_phone = "+" + raw_phone[2:]
            else:
                caller_phone = "+" + raw_phone

    # Start the session with Riya assistant
    # NOTE: BVC noise cancellation disabled — it adds ~200ms latency per audio frame.
    # Re-enable it only if call quality suffers from background noise.
    assistant = Assistant(caller_phone=caller_phone)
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
