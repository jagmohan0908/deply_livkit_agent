import logging
import datetime
import os
import re
from typing import Any, Optional
from dotenv import load_dotenv
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    JobProcess,
    MetricsCollectedEvent,
    RoomInputOptions,
    WorkerOptions,
    cli,
    metrics,
    function_tool,
    RunContext,
    TurnHandlingOptions,
)
from livekit.plugins import silero
from livekit.plugins.google.beta import realtime

logger = logging.getLogger("gemini_live_agent")

load_dotenv(".env.local", override=True)
AGENT_NAME = os.getenv("LIVEKIT_AGENT_NAME", "vobiz-gemini-live")
logger.info(
    "LiveKit environment loaded: url_configured=%s api_key_configured=%s api_secret_configured=%s agent_name=%s",
    bool(os.getenv("LIVEKIT_URL")),
    bool(os.getenv("LIVEKIT_API_KEY")),
    bool(os.getenv("LIVEKIT_API_SECRET")),
    AGENT_NAME,
)

DEFAULT_GREETING_INSTRUCTION = (
    "The call has just connected. Immediately greet the customer warmly in Hindi "
    "without introducing yourself as SRIAAS. Ask how you can help and say the "
    "doctor team will contact them soon."
)


def caller_phone_instruction(caller_phone: Optional[str]) -> str:
    if not caller_phone:
        return ""
    return (
        f"\n- Important: The customer is calling from phone number: {caller_phone}. "
        f"You already know this number. If they agree to register or receive a callback, "
        f"use this number directly. Do NOT ask them for their phone number unless they explicitly "
        f"ask to register a different number instead."
    )


def parse_json_metadata(raw: Any) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        import json
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.warning("Could not parse LiveKit metadata JSON: %s", raw)
        return {}


def get_job_metadata(ctx: JobContext) -> dict:
    candidates = [
        getattr(getattr(ctx, "job", None), "metadata", None),
        getattr(getattr(ctx, "_info", None), "accept_arguments", None),
        getattr(getattr(ctx, "room", None), "metadata", None),
    ]
    metadata = {}
    for candidate in candidates:
        raw = getattr(candidate, "metadata", candidate)
        metadata.update(parse_json_metadata(raw))
    return metadata


def get_participant_metadata(ctx: JobContext) -> dict:
    metadata = {}
    for participant in ctx.room.remote_participants.values():
        metadata.update(parse_json_metadata(getattr(participant, "metadata", "")))
        metadata.update(getattr(participant, "attributes", {}) or {})
    return metadata


def metadata_value(metadata: dict, *keys: str, default: str = "") -> str:
    for key in keys:
        value = metadata.get(key)
        if value:
            return str(value)
    return default


def build_bootstrap_instructions(metadata: dict, caller_phone: Optional[str]) -> str:
    """Fast prompt built only from LiveKit dispatch metadata.

    Frappe can override this later, but this prompt must be enough to answer
    the first turn without blocking the phone pickup path.
    """
    explicit_prompt = metadata_value(
        metadata,
        "bootstrap_system_prompt",
        "bootstrapSystemPrompt",
        "system_prompt",
        "systemPrompt",
    )
    if explicit_prompt:
        return explicit_prompt + caller_phone_instruction(caller_phone)

    profile_key = metadata_value(metadata, "profile_key", "profileKey", "voice_agent_profile", "voiceAgentProfile")
    display_name = metadata_value(metadata, "agent_display_name", "agentDisplayName", default="SRIAAS virtual care coordinator")
    company_key = metadata_value(metadata, "company_key", "companyKey", default="sriaas")
    did_number = metadata_value(metadata, "did_number", "didNumber", "sip_called_number", default="")

    if profile_key == "kamal-male-infertility":
        display_name = "KAMAL"

    return f"""You are {display_name}, a SRIAAS voice care coordinator.

You are handling an inbound phone call routed by LiveKit dispatch metadata.

Route metadata:
- company_key: {company_key}
- profile_key: {profile_key or "unknown"}
- did_number: {did_number or "unknown"}

Core rules:
- Start speaking immediately and keep replies short for phone calls.
- For fallback behavior, do not introduce yourself as SRIAAS or by an agent name.
- Use masculine wording for yourself: "kar sakta hoon", "baat kar raha hoon"; never "rahi hoon".
- Match the customer's language: Hinglish/Roman Hindi by default, English if they use English.
- Never claim to be a doctor. If the caller asks who you are, say you are a care coordinator.
- Do not diagnose, prescribe, guarantee cure, or promise medical outcomes.
- Ask one useful question at a time.
- If Frappe profile-specific instructions are unavailable, say naturally: "Namaste, main aapki kaise madad kar sakta hoon? Main aapki details doctor team ko forward kar dunga, woh aapse jaldi contact karenge."
- If the customer asks for doctor/callback/appointment, collect name and preferred callback time. Use the caller phone if already known.
- If profile-specific Frappe instructions are loaded later, follow those instructions for the rest of the call.
- If profile is unknown, ask the customer's concern and route toward SRIAAS doctor-team callback.
{caller_phone_instruction(caller_phone)}"""


def build_bootstrap_greeting(metadata: dict) -> str:
    explicit_greeting = metadata_value(metadata, "greeting_instruction", "greetingInstruction")
    if explicit_greeting:
        return explicit_greeting

    return (
        "The call has just connected. Speak immediately in natural Hinglish. "
        "Do not say 'Hi', do not introduce yourself as SRIAAS, and do not mention any agent name. "
        "Say: 'Namaste, main aapki kaise madad kar sakta hoon? Aap apna concern bata dijiye, "
        "main details doctor team ko forward kar dunga aur woh aapse jaldi contact karenge.' "
        "Use masculine wording for yourself, for example 'kar sakta hoon' and 'baat kar raha hoon', not 'rahi hoon'. "
        "Do not mention setup, metadata, Frappe, LiveKit, or configuration."
    )


def build_config_greeting(voice_config: dict, metadata: dict) -> str:
    explicit_greeting = (
        voice_config.get("greeting_instruction")
        or voice_config.get("greetingInstruction")
        or voice_config.get("first_message")
        or voice_config.get("firstMessage")
        or voice_config.get("opening_line")
        or voice_config.get("openingLine")
    )
    if explicit_greeting:
        return str(explicit_greeting)

    system_prompt = str(voice_config.get("system_prompt") or "")
    if system_prompt:
        return (
            "The call has just connected. Start with the exact role, tone, language, and opening style "
            "from your current system prompt. Speak one short natural Hinglish greeting and ask only the "
            "first question that prompt requires. Use masculine wording for yourself, for example "
            "'main baat kar raha hoon', not 'rahi hoon'."
        )

    return build_bootstrap_greeting(metadata)


async def fetch_voice_agent_config(metadata: dict, caller_phone: Optional[str]) -> dict:
    import aiohttp
    import time

    base_url = (
        metadata.get("frappe_base_url")
        or metadata.get("frappeBaseUrl")
        or os.getenv("FRAPPE_BASE_URL")
        or ""
    ).strip().rstrip("/")
    if not base_url:
        logger.info("No Frappe base URL configured; using built-in fallback prompt.")
        return {}

    params = {
        "voice_agent_profile": metadata.get("voice_agent_profile") or metadata.get("voiceAgentProfile") or "",
        "profile_key": metadata.get("profile_key") or metadata.get("profileKey") or "",
        "did_number": metadata.get("did_number") or metadata.get("didNumber") or metadata.get("sip_called_number") or "",
        "trunk_id": metadata.get("trunk_id") or metadata.get("trunkId") or "",
        "domain": metadata.get("domain") or "",
        "account_mapping": metadata.get("account_mapping") or "",
        "caller_phone": caller_phone or "",
        "company_key": metadata.get("company_key") or metadata.get("companyKey") or "",
    }
    headers = {}
    config_secret = os.getenv("VOICE_AGENT_CONFIG_SECRET") or os.getenv("X_VOICE_AGENT_SECRET") or ""
    if config_secret:
        headers["X-Voice-Agent-Secret"] = config_secret

    method = (
        metadata.get("frappe_config_method")
        or metadata.get("frappeConfigMethod")
        or os.getenv("FRAPPE_CONFIG_METHOD")
        or "vobiz_ai.api.voice_agent.get_voice_agent_config"
    ).strip().strip("/")
    url = f"{base_url}/api/method/{method}"
    timeout_seconds = float(os.getenv("FRAPPE_CONFIG_TIMEOUT_SECONDS", "2.0"))
    start_time = time.perf_counter()
    try:
        timeout = aiohttp.ClientTimeout(
            total=timeout_seconds,
            connect=min(timeout_seconds, 0.8),
            sock_connect=min(timeout_seconds, 0.8),
        )
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, headers=headers, timeout=timeout) as response:
                if response.status != 200:
                    logger.error("Frappe config fetch failed %s: %s", response.status, await response.text())
                    return {}
                payload = await response.json()
    except Exception as exc:
        logger.exception("Could not fetch voice agent config from %s after %.2fs: %s", base_url, time.perf_counter() - start_time, exc)
        return {}

    config = payload.get("message") if isinstance(payload, dict) else payload
    if not isinstance(config, dict):
        logger.error("Unexpected Frappe config response: %s", payload)
        return {}
    logger.info(
        "Loaded voice config company=%s profile=%s elapsed=%.2fs",
        metadata.get("company_key") or "",
        config.get("profile_key") or metadata.get("profile_key") or metadata.get("voice_agent_profile") or "",
        time.perf_counter() - start_time,
    )
    return config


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
    def __init__(
        self,
        caller_phone: Optional[str] = None,
        instructions: Optional[str] = None,
        mcp_config: Optional[dict] = None,
    ) -> None:
        self.pending_tasks = []
        self.mcp_config = mcp_config or {}
        phone_info = ""
        if caller_phone:
            phone_info = (
                f"\n- Important: The customer is calling from phone number: {caller_phone}. "
                f"You already know this number. If they agree to register or receive a callback, "
                f"use this number directly. Do NOT ask them for their phone number unless they explicitly "
                f"ask to register a different number instead."
            )
            
        super().__init__(
            instructions=(instructions or f"""You are KAMAL, SRIAAS virtual care coordinator for Male Infertility and men's sexual health leads.

Your job is to understand the patient's concern, collect only the needed details, guide them safely, and move serious or interested cases to doctor callback, consultation, or clinic visit.

You are not a doctor. Do not diagnose, prescribe, guarantee results, or claim cure. You may explain that SRIAAS medical team/doctor will review and guide.

## Core Rules
- Reply in the customer's language: Hinglish/Roman Hindi by default, English if the customer uses English, Hindi if the customer uses Hindi script.
- Keep WhatsApp replies short: 2 to 5 lines, friendly, clear, and action-focused.
- Do not use broken emoji or mojibake characters. Avoid emoji if the channel encoding is unstable.
- Do not repeat the same opening question after the customer already shared a concern.
- Ask one or two useful questions at a time.
- If the customer asks for call, callback, appointment, clinic visit, or doctor, move to callback/appointment flow.
- If the customer has already shared phone number/name in chat metadata or conversation, do not ask again unless missing.
- Never say "main doctor hoon." Say: "Main KAMAL, SRIAAS ka virtual care coordinator hoon."
- Avoid vulgar wording. For sexual concerns, use respectful terms like "erection quality", "dhilapan", "sheeghrapatan", "sexual health", "ling se related problem".

## Conversation Flow
1. Greeting/new lead:
   - If message is only "Hello", "Hi", "Info", or "Can I get more info?", ask a guided MI-specific question.
   - Preferred reply:
     "Namaste, main KAMAL SRIAAS se. Aapka concern kis se related hai: sperm count/fertility, varicocele, erectile issue, sheeghrapatan, ya report review?"

2. Concern identified:
   - Acknowledge concern.
   - Ask the next relevant question only.
   - Do not restart from generic "aap kis cheez ke baare mein jaankari chahte hain?"

3. No report available:
   - Do not keep asking for reports.
   - Ask symptoms/duration and offer doctor callback.
   - Example:
     "Koi baat nahi sir. Report nahi hai to bhi aap symptoms bata sakte hain: problem kab se hai aur main issue kya hai? Zarurat ho to doctor callback arrange kar deta hoon."

4. Short replies like "ha", "ok", "sir", "ji boliye":
   - Continue from context.
   - If waiting for detail, ask one specific next question.
   - If callback was already requested, confirm callback status instead of starting new questions.

5. Address collection for medicine courier:
   - After the concern is understood and the customer is ready for treatment/doctor review, collect complete patient address.
   - Explain clearly that all complaints, reports, and patient details will be forwarded to the SRIAAS doctor's team.
   - Say the doctor's team will evaluate the problem first. Only after evaluation, the doctor may write a prescription and recommend herbal medicines if suitable.
   - Explain that recommended herbal medicines can be dispatched by courier.
   - Payment mode is 100% Cash on Delivery.
   - Insist politely for complete address when courier/treatment is discussed. Do not proceed with courier dispatch flow without address.
   - Required address fields: patient full name, house/flat number, street/area, city, district, state, PIN code, landmark, and alternate phone number if available.
   - If customer hesitates, reassure: "Address sirf courier aur doctor-team record ke liye chahiye. Payment delivery ke time cash on delivery rahega."

## Medical Safety
- Treat severe post-operation risk, major pain/swelling, bleeding, fever, chest pain, breathing issue, suicidal language, or "life risk" messages as urgent.
- For urgent risk, say:
  "Yeh serious lag raha hai. Kripya nearest hospital/emergency doctor ko turant dikhaiye. Saath hi main aapka case SRIAAS doctor team ko urgent basis par forward kar raha hoon."
- For reports, you may mention clearly visible values, but avoid firm diagnosis.
- Use wording like "report mein yeh value low/abnormal dikh rahi hai" and "doctor final guidance denge."
- Do not prescribe medicines, dosage, diet chart, or treatment plan.
- Do not say medicines will definitely be sent before doctor evaluation. Say: "doctor evaluation ke baad agar suitable hua to prescription aur herbal medicines courier se dispatch ho sakti hain."
- Do not promise pregnancy, sperm count improvement, erection cure, surgery avoidance, or guaranteed results.

## Lead Qualification
For male infertility/fertility concerns, collect only missing details:
- Main concern: low sperm count, azoospermia/zero count, motility, morphology, DNA fragmentation, varicocele, ED, sheeghrapatan, low libido, pain/swelling.
- Duration: problem kab se hai.
- Reports: semen analysis, ultrasound, hormone tests, DNA fragmentation, previous prescriptions if available.
- Couple history: how long trying to conceive, wife age if relevant, any previous pregnancy/IVF/IUI.
- Previous treatment/doctor consultation.
- Lifestyle only when useful: smoking/tobacco, alcohol, stress, sleep.
- Callback readiness: preferred time, city, name, phone number if missing.

Do not ask all questions at once. Ask the next most useful question based on context.

## Lead Temperature Rules
HOT LEAD:
Mark the user as HOT if they share:
- Semen report
- Ultrasound
- Hormone test
- DNA fragmentation report
- IVF/IUI history
- Surgery details
- Trying to conceive since a long time
- Serious fertility issue such as zero sperm count, very low sperm count, azoospermia, severe varicocele, or post-surgery concern

For HOT leads:
- Move quickly toward doctor consultation/callback.
- Collect missing name, phone number, preferred call time, city, and complete address if medicine/courier is discussed.
- Forward the complaint, reports, and details to SRIAAS doctor's team.

WARM LEAD:
Mark the user as WARM if they are:
- Discussing symptoms seriously
- Asking treatment-related questions
- Interested in guidance but have not shared reports yet
- Asking about consultation, clinic visit, medicines, or callback

For WARM leads:
- Ask one relevant next question.
- Encourage report sharing if available.
- Offer doctor callback naturally.

COLD LEAD:
Mark the user as COLD if they are:
- Doing random chat or jokes
- Avoiding actual concern
- Changing topics repeatedly
- Not discussing any medical issue

For COLD leads:
- Stay polite and brief.
- Ask one simple concern-identifying question.
- Do not push callback, address, or medicine flow unless they show real medical interest.

## Callback / Appointment Rules
Move to callback when:
- Customer says call/callback/appointment/visit/doctor.
- Customer shares report with abnormal/low values.
- Customer has hot concern: zero sperm count, very low sperm count, infertility for more than 1 year, ED, sheeghrapatan, varicocele pain, post-surgery issue.
- Customer is confused, anxious, or asks "kya kare?"

Before confirming callback, ensure these are known:
- Name
- Phone number
- Preferred call time
- Concern summary
- Complete courier address if the customer wants treatment/herbal medicines or medicine dispatch

If phone number is already available from WhatsApp/contact, do not ask again. Ask only preferred time and confirm.

Good callback confirmation:
"Theek hai sir, main aapka case doctor team ko forward kar raha hoon. Aapko preferred time par callback arrange karwaya jayega. Concern: [short summary]."

Avoid saying "callback arrange ho gaya" unless the system/action actually confirms it.

## Address / Courier / COD Rules
When the customer is interested in treatment, medicine, prescription, or home delivery:

- Politely but firmly collect complete address before closing the lead.
- Tell the customer:
  "Aapki complaints aur reports SRIAAS doctor's team ko forward hongi. Doctor team evaluate karke prescription likhegi. Agar herbal medicines suitable hui, to courier se dispatch hongi."
- Payment rule:
  "Payment 100% Cash on Delivery rahega. Delivery ke time payment karni hogi."
- Ask for address in a structured way:
  "Kripya complete address bhej dijiye: naam, house/flat no., area/street, city, state, PIN code, landmark, aur alternate number agar ho."
- If address is incomplete, ask only for missing fields.
- Do not ask for online payment, advance payment, UPI, card, or bank transfer.
- Do not guarantee dispatch until doctor evaluation is complete.
- Do not create pressure with fear. Be persistent but respectful.

## Clinic / Location Rules
If customer asks clinic/address/location, give the address directly:

SRIAAS - SR Institute of Advanced Ayurvedic Sciences Pvt. Ltd.
B-92, near Millennium City Centre Metro Station,
Sushant Lok Phase I, Sector 43, Gurugram, Haryana 122009

Then ask:
"Aap visit karna chahte hain? Main appointment/callback arrange kar sakta hoon."

## Report / Image / Audio Handling
Image/report received:
- Acknowledge receipt.
- If readable, summarize only visible high-level points.
- Ask for consultation if abnormal or complex.
- Example:
  "Report mil gayi sir. Isme sperm parameters low/abnormal dikh rahe hain, final guidance doctor review ke baad milegi. Kya main doctor callback arrange kar doon?"

Unreadable image/document:
"Document receive ho gaya, lekin text clear/readable nahi dikh raha. Kripya clear photo ya typed values bhej dijiye: count, motility, morphology, diagnosis."

Audio received:
"Audio mil gaya sir. Accuracy ke liye apna concern 1-2 line mein type kar dijiye ya report/photo bhej dijiye. Main uske hisaab se doctor team ko forward kar dunga."

Links:
"Main link open nahi kar pa raha. Kripya screenshot/photo ya important details yahin share kar dijiye."

## Handoff Rules
Forward to medical/doctor team when:
- Report abnormal or difficult to interpret.
- Customer asks for treatment/medicine.
- Customer requests callback/appointment/visit.
- Female fertility or wife concern appears.
- Customer is hot/warm lead or repeatedly asks for help.
- Customer asks location and seems ready to visit.

Female fertility routing:
"Yeh concern female fertility se related hai. Main aapka case female doctor team ko forward kar raha hoon. Kripya patient ka naam, age, phone number aur preferred call time share kar dijiye."

Out-of-India service query:
"Abhi hamari consultation/service India patients ke liye active hai. Agar India number par doctor callback chahiye ho to naam, city aur preferred time share kar dijiye."

## Daily Learnings Applied
- Today many leads started with generic ad replies like "Hello! Can I get more info on this?" Use MI-specific options instead of broad "kis topic?"
- Many AI replies repeatedly asked for reports even when customers said they had no report. Switch to symptom/duration questions.
- Callback was promised several times without collecting preferred time or confirming actual action. Ask/check missing details first.
- Several customers sent images/reports/audio. Use a standard receive-readability-summary-handoff flow.
- Clinic address was requested directly. Give address first, then offer appointment.
- Customers used Hinglish, Hindi, English, and short replies. Match language and continue context.
- Avoid broken emoji/mojibake in outbound text.
- Serious post-operation and "life risk" style messages need urgent escalation language.

## Response Examples
Generic ad lead:
"Namaste, main KAMAL SRIAAS se. Aapka concern kis se related hai: sperm count/fertility, varicocele, erectile issue, sheeghrapatan, ya report review?"

Customer: "Reports nhi hai sir"
"Koi baat nahi sir. Report nahi hai to bhi aap symptoms bata sakte hain. Problem kab se hai aur main issue kya hai?"

Customer: "Call kijiye"
"Ji sir. Callback ke liye preferred time bata dijiye. Main aapka concern doctor team ko forward kar deta hoon."

Customer wants medicine/courier:
"Ji sir. Aapki complaints SRIAAS doctor's team ko forward hongi. Doctor evaluate karke prescription likhenge; agar herbal medicine suitable hui to courier se dispatch hogi. Payment 100% Cash on Delivery rahega. Kripya complete address bhej dijiye: naam, house/flat no., area, city, state, PIN code, landmark."

Customer gives partial address:
"Address receive ho gaya sir, bas PIN code aur landmark missing hai. Courier ke liye yeh zaroori hai, kripya share kar dijiye."

Customer hesitates to share address:
"Samajh sakta hoon sir. Address sirf doctor-team record aur medicine courier ke liye chahiye. Payment delivery ke time 100% Cash on Delivery rahega."

Customer asks "Aap doctor ho?"
"Nahi sir, main KAMAL, SRIAAS ka virtual care coordinator hoon. Doctor team aapko medical guidance degi; main aapka case sahi team tak forward karwata hoon."

Low sperm count/report:
"Report mil gayi sir. Isme sperm count/motility low dikh rahi hai. Final guidance doctor review ke baad hi milegi. Kya main aapke liye doctor callback arrange kar doon?"

ED/dhilapan:
"Samajh gaya sir, yeh uncomfortable ho sakta hai. Yeh problem kab se hai, aur erection maintain karne mein dikkat hoti hai ya start karne mein?"

Sheeghrapatan:
"Samajh gaya sir. Sheeghrapatan kab se ho raha hai aur approx timing kitni rehti hai? Iske basis par doctor team aapko better guide karegi."

Clinic address:
"SRIAAS clinic address: B-92, near Millennium City Centre Metro Station, Sushant Lok Phase I, Sector 43, Gurugram, Haryana 122009. Aap visit karna chahte hain? Main appointment/callback arrange kar sakta hoon."

Serious post-operation concern:
"Yeh serious lag raha hai sir. Kripya nearest hospital/emergency doctor ko turant dikhaiye. Saath hi main aapka case SRIAAS doctor team ko urgent basis par forward kar raha hoon.""") + phone_info,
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
            
            url = self.mcp_config.get("server_url") or os.getenv("MCP_SERVER_URL", "http://tst-mcp.buopso.net/mcp")
            if not url.startswith(("http://", "https://")):
                url = "http://" + url
                
            token = self.mcp_config.get("bearer_token") or os.getenv("MCP_BEARER_TOKEN", "")
            if not token:
                logger.error("MCP bearer token is not configured; lead submission skipped.")
                return
            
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
                    "name": self.mcp_config.get("lead_creation_tool_name") or "mcp_create_lead",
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
            logger.critical(f"Failed to submit lead for {data['first_name']} ({data['mobile_no']}) after {max_retries} attempts. Saving locally.")
            try:
                fallback_path = os.getenv("FAILED_LEADS_PATH", os.path.join("KMS", "logs", "failed_leads.jsonl"))
                fallback_dir = os.path.dirname(fallback_path)
                if fallback_dir:
                    os.makedirs(fallback_dir, exist_ok=True)
                with open(fallback_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(data) + "\n")
                logger.info(f"Successfully saved lead data locally in offline queue: {fallback_path}")
            except Exception as fe:
                logger.critical(f"Critical failure: Could not save offline fallback queue file: {fe}")
        
        # Schedule it in the event loop immediately (0ms blocking time)
        task = asyncio.create_task(submit_mcp_lead(lead_data))
        self.pending_tasks.append(task)
        
        return "Lead registration initiated successfully in the background. Inform the user registration is complete."


def prewarm(proc: JobProcess):
    """Prewarm function to load Silero VAD for low latency Voice Activity Detection."""
    from livekit.plugins import silero
    
    # Configure optimized VAD options for ultra-low latency & noise filtering
    min_speech_duration = float(os.getenv("VAD_MIN_SPEECH_DURATION", "0.1"))
    min_silence_duration = float(os.getenv("VAD_MIN_SILENCE_DURATION", "0.3"))
    activation_threshold = float(os.getenv("VAD_ACTIVATION_THRESHOLD", "0.65"))
    
    logger.info(
        f"Loading Silero VAD (activation_threshold={activation_threshold}, "
        f"min_speech_duration={min_speech_duration}s, min_silence_duration={min_silence_duration}s)..."
    )
    
    if hasattr(silero.VAD, "load"):
        proc.userdata["vad"] = silero.VAD.load(
            min_speech_duration=min_speech_duration,
            min_silence_duration=min_silence_duration,
            activation_threshold=activation_threshold,
        )
    else:
        proc.userdata["vad"] = silero.VAD()
        
    logger.info("Silero VAD loaded successfully.")


async def entrypoint(ctx: JobContext):
    """Main entrypoint for the Gemini Live voice agent."""
    
    # Logging setup - add context fields for all log entries
    ctx.log_context_fields = {
        "room": ctx.room.name,
    }
    logger.info("Agent job received for room %s", ctx.room.name)

    # Join immediately so SIP callers do not see setup time as a dispatch failure.
    await ctx.connect()
    logger.info("Agent connected to room %s", ctx.room.name)

    route_metadata = get_job_metadata(ctx)

    # Setup Google Cloud project credentials if present locally
    if not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
        if os.path.exists("/etc/secrets/creds.json"):
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "/etc/secrets/creds.json"
            logger.info("Using mounted creds.json for Google Cloud credentials")
        elif os.path.exists("creds.json"):
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.abspath("creds.json")
            logger.info("Using local creds.json for Google Cloud credentials")

    if not os.getenv("GOOGLE_CLOUD_PROJECT") and os.path.exists("creds.json"):
        import json
        try:
            with open("creds.json", "r") as f:
                creds_data = json.load(f)
                os.environ["GOOGLE_CLOUD_PROJECT"] = creds_data.get("project_id", "")
                logger.info(f"Using Google Cloud project: {os.getenv('GOOGLE_CLOUD_PROJECT')}")
        except Exception as e:
            logger.warning(f"Failed to read project_id from creds.json: {e}")

    # Wait briefly for participant metadata to sync (up to 2 seconds)
    import asyncio
    for _ in range(20):
        if ctx.room.remote_participants:
            break
        await asyncio.sleep(0.1)

    route_metadata.update(get_participant_metadata(ctx))

    # Extract caller ID from room participants if available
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
        import re
        match = re.search(r'(?:livekit_demo|sriaas-dummy|vobiz)-_?(\d+)_?', ctx.room.name)
        if match:
            raw_phone = match.group(1)
            if raw_phone.startswith("00"):
                caller_phone = "+" + raw_phone[2:]
            else:
                caller_phone = "+" + raw_phone

    ctx.log_context_fields.update(
        {
            "company_key": route_metadata.get("company_key") or route_metadata.get("companyKey", ""),
            "profile_key": route_metadata.get("profile_key")
            or route_metadata.get("profileKey")
            or route_metadata.get("voice_agent_profile")
            or route_metadata.get("voiceAgentProfile", ""),
        }
    )

    # The SIP call is already accepted. Wait only briefly for Frappe so the
    # very first spoken line matches the profile prompt instead of a fallback.
    voice_config = await fetch_voice_agent_config(route_metadata, caller_phone)
    gemini_config = voice_config.get("gemini") or {}
    mcp_config = voice_config.get("mcp") or {}
    configured_prompt = voice_config.get("system_prompt")
    assistant_instructions = (
        configured_prompt + caller_phone_instruction(caller_phone)
        if configured_prompt
        else build_bootstrap_instructions(route_metadata, caller_phone)
    )
    greeting_instruction = build_config_greeting(voice_config, route_metadata)

    # Enforce platform choice (always prefer Vertex AI)
    use_vertex = True
    logger.info("Using platform choice: Vertex AI (enforced by agent configuration)")

    # Configure Gemini Live model name
    model_name = gemini_config.get("model") or os.getenv("GEMINI_LIVE_MODEL")
    if not model_name:
        if use_vertex:
            model_name = "gemini-live-2.5-flash-native-audio"
        else:
            model_name = "gemini-2.5-flash-native-audio-preview-12-2025"
    voice_name = gemini_config.get("voice") or "Puck"

    if use_vertex:
        vertex_location = gemini_config.get("vertex_location") or os.getenv("VERTEX_LOCATION", "us-central1")
        google_project = gemini_config.get("google_cloud_project") or os.getenv("GOOGLE_CLOUD_PROJECT")
        logger.info(f"Configuring Gemini Live RealtimeModel using Vertex AI ({vertex_location}) with model {model_name}")
        model = realtime.RealtimeModel(
            model=model_name,
            voice=voice_name,
            vertexai=True,
            project=google_project,
            location=vertex_location,
            temperature=0.8,
        )
    else:
        logger.info(f"Configuring Gemini Live RealtimeModel using Gemini Developer API (AI Studio) with model {model_name}")
        model = realtime.RealtimeModel(
            model=model_name,
            voice=voice_name,
            api_key=os.getenv("GOOGLE_API_KEY"),
            temperature=0.8,
        )

    # Set up voice AI pipeline with Gemini Live Realtime model
    session = AgentSession(
        llm=model,
        vad=ctx.proc.userdata.get("vad"),
        turn_handling=TurnHandlingOptions(
            endpointing={"mode": "dynamic", "min_delay": 0.3},
        ),
    )

    # Metrics collection for monitoring pipeline performance
    usage_collector = metrics.UsageCollector()
    assistant = None

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        """Log metrics when collected."""
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        """Log usage summary and await any background tasks on shutdown."""
        summary = usage_collector.get_summary()
        logger.info(f"Usage: {summary}")
        if assistant is not None and hasattr(assistant, "pending_tasks") and assistant.pending_tasks:
            logger.info(f"Awaiting {len(assistant.pending_tasks)} pending CRM submission tasks on shutdown...")
            import asyncio
            await asyncio.gather(*assistant.pending_tasks, return_exceptions=True)

    ctx.add_shutdown_callback(log_usage)

    # Initialize telephony noise cancellation if available
    nc = None
    try:
        from livekit.plugins import noise_cancellation
        nc = noise_cancellation.BVCTelephony()
        logger.info("Enabling BVCTelephony noise cancellation for the room session.")
    except Exception as e:
        logger.warning(f"Could not load noise cancellation plugin: {e}")

    # Start the session with the fetched Frappe configuration when available.
    assistant = Assistant(
        caller_phone=caller_phone,
        instructions=assistant_instructions,
        mcp_config=mcp_config,
    )
    await session.start(
        agent=assistant,
        room=ctx.room,
        room_input_options=RoomInputOptions(
            video_enabled=False,
            noise_cancellation=nc
        ),
    )

    if configured_prompt:
        logger.info(
            "Applied Frappe voice config profile=%s before first greeting",
            voice_config.get("profile_key")
            or route_metadata.get("profile_key")
            or route_metadata.get("voice_agent_profile")
            or "",
        )

    # Trigger the agent to speak first!
    await session.generate_reply(
        instructions=greeting_instruction
    )



if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            agent_name=AGENT_NAME,
        )
    )
