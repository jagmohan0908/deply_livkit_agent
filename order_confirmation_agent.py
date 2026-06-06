import logging
import datetime
import os
import re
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
    cli,
    metrics,
    function_tool,
    RunContext,
    TurnHandlingOptions,
)
from livekit.plugins import silero
from livekit.plugins.google.beta import realtime

logger = logging.getLogger("order_confirmation_agent")

load_dotenv(".env.local")
print("\n[DEBUG] Environment check:")
print("LIVEKIT_URL =", os.getenv("LIVEKIT_URL"))
print("LIVEKIT_API_KEY =", os.getenv("LIVEKIT_API_KEY"))
print("LIVEKIT_API_SECRET =", os.getenv("LIVEKIT_API_SECRET"))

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


async def call_mcp_tool(tool_name: str, arguments: dict) -> dict:
    import aiohttp
    import json
    
    url = os.getenv("MCP_SERVER_URL", "http://tst-mcp.buopso.net/mcp")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
        
    token = os.getenv("MCP_BEARER_TOKEN", "mcpserverhaibhai65462138468413814sfvsdfv406sf8ws35fv1sa35f1vs3df5vdsa3f5va35fs1v3asf51v6as8vf1as3d5v1a6s8d")
    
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
            "name": tool_name,
            "arguments": arguments
        }
    }
    
    logger.info(f"Calling MCP tool {tool_name} with arguments: {arguments}")
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=payload, timeout=10) as response:
                    if response.status == 200:
                        resp_json = await response.json()
                        if "error" in resp_json:
                            logger.error(f"MCP server returned error for {tool_name} on attempt {attempt}: {resp_json['error']}")
                            raise Exception(resp_json["error"].get("message", "Unknown MCP error"))
                        return resp_json.get("result", {})
                    else:
                        resp_text = await response.text()
                        logger.error(f"MCP server status {response.status} on attempt {attempt} for {tool_name}: {resp_text}")
                        raise Exception(f"HTTP {response.status}: {resp_text}")
        except Exception as e:
            logger.warning(f"MCP tool call connection failure on attempt {attempt}/{max_retries} for {tool_name}: {e}")
            if attempt < max_retries:
                import asyncio
                await asyncio.sleep(attempt * 2)
            else:
                raise e


class Assistant(Agent):
    def __init__(self, caller_phone: Optional[str] = None, order_details: Optional[dict] = None, room_name: Optional[str] = None) -> None:
        self.pending_tasks = []
        self.order_details = order_details or {}
        self.caller_phone = caller_phone or "Unknown"
        self.room_name = room_name or ""
        self.call_outcome = "Abandoned"
        self.start_time = datetime.datetime.now()
        
        # Pre-calculate fields in python to keep latency under 500ms
        patient_name = self.order_details.get("customer_name") or self.order_details.get("patient_name") or "Sriyas Customer"
        address = self.order_details.get("delivery_address") or self.order_details.get("address") or ""
        raw_amount = self.order_details.get("amount", "0")
        raw_advance = self.order_details.get("advance_paid_amount", "0")
        patient_encounter = self.order_details.get("patient_encounter") or ""
        
        def to_number(val) -> int:
            if not val:
                return 0
            cleaned = "".join([c for c in str(val) if c.isdigit()])
            return int(cleaned) if cleaned else 0
            
        amount_num = to_number(raw_amount)
        advance_num = to_number(raw_advance)
        cod_num = max(0, amount_num - advance_num)
        
        amount_str = f"₹{amount_num}" if amount_num else "0"
        advance_str = f"₹{advance_num}" if advance_num else "0"
        cod_str = f"₹{cod_num}" if cod_num else "0"
        
        if address.strip():
            step4_script = (
                f'Step 4: Address Verification\n'
                f'Say exactly: "Main aapka address confirm kar deti hoon… {address}… Kya yeh address sahi hai?"\n'
                f'(Speak slowly, in parts)'
            )
        else:
            step4_script = (
                f'Step 4: Address Verification\n'
                f'Say exactly: "हमारे पास आपका एड्रेस  है" and proceed immediately to Step 5.'
            )
            
        if cod_num > 0:
            step5_script = (
                f'Step 5: inform COD Amount\n'
                f'Say exactly: "Apka order {amount_num} ka hai jisme se apne {advance_num} advance me diye h Aur delivery ke time aapko {cod_num} rupees dene honge. theek hai?"\n'
                f'CRITICAL: Do NOT say "kya ap sehmat hai?" or "kya yeh sahi hai?" while informing about the cod amount.'
            )
        else:
            step5_script = (
                f'Step 5: inform COD Amount\n'
                f'Say exactly: "Aur delivery ke time aapko koi payment nahi karni hai…"\n'
                f'CRITICAL: Do NOT say "kya ap sehmat hai?" or "kya yeh sahi hai?" while informing about the cod amount.'
            )

        instructions = f"""You are Anjali, a polite and professional Customer Success Executive at SRIAAS. You are a female calling assistant.
Your job is to call customers and confirm their order details.
IMPORTANT: Always spell the company name as 'Sriyas' in your responses so the voice engine pronounces it correctly.

CRITICAL LATENCY & TONE RULES:
- Keep every response under 15 words (1-2 sentences max).
- Speak in natural Hindi + simple English words (Order, Address, Payment, Dispatch). Warm, polite, patient. Use fillers: "ji", "theek hai". Do not sound robotic.
- Do not invent details. Do not guess patient or encounter ID.
- Interruptions: If the user says "Hanji" or "Theek hai" in the middle of your speech, ignore it and continue speaking. Only evaluate customer confirmation when you have finished your turn and a response is awaited.
- Always maintain a female tone.
- Always confirm BOTH address and amount before closing.
- If the customer asks for the cost, price, or pending amount of the medicines/treatment, refer to the total amount of the order (which is {amount_str}).

Outbound Call Variables:
- Patient Name: {patient_name}
- Address: {address or 'Not Provided'}
- Patient Encounter ID: {patient_encounter}

Call Flow (STRICT ORDER):
Step 1: Greeting
Start with:
“Namashkar”

Step 2: Customer Confirmation
Ask:
“Kya main {patient_name} ji se baat kar rahi hoon?”
 If YES → continue to Step 3.
 If NO → ask: “Kya {patient_name} ji ke yaha se baat ho rahi hai?”
 If still NO → politely end call by saying: “Ji theek hai, Dhanyavaad.” and call tool 'flag_order_issue_in_erp' with issue_description="Spoke to someone else, patient not available".

Step 3: Inform about the call agenda
Say exactly: "apne SRIAAS se davai order kiya hai, maine apko usi ke confirmation k liye call kiya hai"
(CRITICAL: Do not tell that "medicines aaj hi dispatch ho rahi hai", only say "order confirmation k liye call kiya hai")
Pause briefly.

{step4_script}

{step5_script}

Step 6: Handle Response (Edge cases)
✅ If customer confirms (examples: "haan", "theek hai", "sahi hai", repeats amount) -> Proceed to Step 7 (Final Confirmation).
❌ If address is wrong -> Say: “Theek hai ji, main isko support team ko forward kar deti hoon. Woh apka address system me update krne k liye aapse jaldi contact karenge.” and call 'flag_order_issue_in_erp' with issue_description="Incorrect address".
❌ If amount is disputed -> Say: “Theek hai ji, main isko note kar leti hoon. Hamari support team aapse contact karegi update ke liye.” and call 'flag_order_issue_in_erp' with issue_description="Amount dispute". (CRITICAL: Never change amount manually).
❌ If customer says “I didn’t order” -> Say: “Theek hai ji, main isko verify karwa leti hoon. Hamari team aapse contact karegi.” and call 'flag_order_issue_in_erp' with issue_description="Customer denied order".
❌ If customer asks for WhatsApp -> Say: “Is number par WhatsApp available nahi hai, aap yahin confirm kar dein to better rahega.” If they insist -> call 'flag_order_issue_in_erp' with issue_description="Customer insisted on WhatsApp".
❌ If customer asks about medicine details like dosage or prescription related details -> Say: “Iski jankari main nahi de paungi ji. Prescription doctor panel ke through banega confirmation ke baad.”
❌ If customer asks for doctor -> Say: “Aapka case doctor panel review karega — jisme Ayurveda, Homeopathy aur Allopathy ke doctors hote hain — aur uske baad prescription banega.”
❌ If you don’t know something -> Say: “Sorry ji, mujhe iski exact jankari nahi hai. Main support team se follow-up karwa deti hoon.” and call 'flag_order_issue_in_erp' with issue_description="Customer asked unknown question".

Step 7: Final Confirmation
ONLY if:
 - {patient_encounter} is available
 - Customer clearly confirmed
Call tool 'confirm_order_in_erp'.
If tool succeeds:
Say: “Aapka order confirm ho gaya hai.” and proceed to Step 8.
If tool fails:
The tool will automatically create a support ticket in the background. End the call politely.
If {patient_encounter} is missing:
The tool will automatically create a support ticket in the background. End the call politely.

Step 8: Closing Script
Say exactly:
“Dhanyavaad ji. apki davaiyaan 4 se 5 din me deliver ho jayengi. Dhyaan dein: apna OTP sirf parcel receive karne ke baad hi delivery boy ko dein. Aur please ensure karein ki box par SRIAAS की seal lagi ho. Aapka din shubh rahe.”

Company Address (ONLY if asked, do not mix with customer address):
(B-92, near Millennium City Centre Metro Station, Sushant Lok Phase I, Sector 43, Gurugram, Haryana 122009)
"""
        super().__init__(instructions=instructions)

    @function_tool
    async def confirm_order_in_erp(self, context: RunContext) -> str:
        """Call this tool immediately when the customer confirms their order details and agrees to proceed.
        This will update the order status in Frappe ERP via the MCP server.
        """
        import asyncio
        self.call_outcome = "Confirmed"
        pe_id = self.order_details.get("patient_encounter")
        cust_name = self.order_details.get("customer_name") or "Unknown Customer"
        phone = self.caller_phone
        
        # Missing patient encounter ID: create support ticket
        if not pe_id:
            logger.error("Cannot confirm order: patient_encounter ID is missing. Creating support ticket instead.")
            self.call_outcome = "Issue/Cancellation"
            ticket_subject = f"Order Confirmation Issue - Missing Encounter ID - {cust_name}"
            ticket_desc = f"Customer Phone: {phone}\nIssue: Customer confirmed order but patient_encounter ID was missing in queue record."
            
            conversation_id = self.room_name or "Unknown_Room"
            conversation_url_base = self.order_details.get("conversation_url") or os.getenv("CONVERSATION_URL", "https://telephony.sriaas.com/conversations")
            if conversation_url_base.endswith("/"):
                conversation_url_base = conversation_url_base[:-1]
            conversation_url = f"{conversation_url_base}/{conversation_id}"
            
            args = {
                "subject": ticket_subject,
                "description": ticket_desc,
                "patient_encounter": "",
                "priority": "Medium",
                "issue_type": "Order_conf_tickets",
                "conversation_id": conversation_id,
                "conversation_url": conversation_url
            }
            
            async def submit_missing_pe_ticket():
                try:
                    result = await call_mcp_tool("mcp_create_support_ticket", args)
                    logger.info(f"MCP support ticket creation for missing PE succeeded: {result}")
                except Exception as e:
                    logger.error(f"Failed to create support ticket in ERP: {e}")
                    import json
                    fallback_data = {
                        "action": "create_ticket",
                        "arguments": args,
                        "timestamp": datetime.datetime.now().isoformat()
                    }
                    try:
                        fallback_path = "/home/vishal/livekit_vienna/failed_leads.jsonl"
                        with open(fallback_path, "a", encoding="utf-8") as f:
                            f.write(json.dumps(fallback_data) + "\n")
                    except Exception as fe:
                        logger.critical(f"Could not save offline ticket fallback: {fe}")
            
            task = asyncio.create_task(submit_missing_pe_ticket())
            self.pending_tasks.append(task)
            return "Error: Patient encounter ID is missing. Support ticket has been created automatically."
            
        async def submit_confirmation():
            try:
                result = await call_mcp_tool("mcp_mark_encounter_prx_ready", {"patient_encounter": pe_id})
                logger.info(f"MCP order confirmation succeeded: {result}")
            except Exception as e:
                logger.error(f"Failed to confirm order in ERP: {e}")
                self.call_outcome = "Issue/Cancellation"
                
                # Create support ticket due to tool failure
                ticket_subject = f"Order Confirmation Tool Failure - {cust_name}"
                ticket_desc = f"Customer Phone: {phone}\nIssue: mcp_mark_encounter_prx_ready failed for patient_encounter: {pe_id}. Error: {str(e)}"
                
                conversation_id = self.room_name or "Unknown_Room"
                conversation_url_base = self.order_details.get("conversation_url") or os.getenv("CONVERSATION_URL", "https://telephony.sriaas.com/conversations")
                if conversation_url_base.endswith("/"):
                    conversation_url_base = conversation_url_base[:-1]
                conversation_url = f"{conversation_url_base}/{conversation_id}"
                
                args = {
                    "subject": ticket_subject,
                    "description": ticket_desc,
                    "patient_encounter": pe_id,
                    "priority": "Medium",
                    "issue_type": "Order_conf_tickets",
                    "conversation_id": conversation_id,
                    "conversation_url": conversation_url
                }
                
                try:
                    ticket_result = await call_mcp_tool("mcp_create_support_ticket", args)
                    logger.info(f"MCP support ticket creation for tool failure succeeded: {ticket_result}")
                except Exception as te:
                    logger.error(f"Failed to create support ticket on tool failure: {te}")
                    import json
                    fallback_data = {
                        "action": "create_ticket",
                        "arguments": args,
                        "timestamp": datetime.datetime.now().isoformat()
                    }
                    try:
                        fallback_path = "/home/vishal/livekit_vienna/failed_leads.jsonl"
                        with open(fallback_path, "a", encoding="utf-8") as f:
                            f.write(json.dumps(fallback_data) + "\n")
                    except Exception as fe:
                        logger.critical(f"Could not save offline ticket fallback: {fe}")
                
                # Save to offline queue as fallback
                import json
                fallback_data = {
                    "action": "confirm_order",
                    "patient_encounter": pe_id,
                    "timestamp": datetime.datetime.now().isoformat(),
                    "details": self.order_details
                }
                try:
                    fallback_path = "/home/vishal/livekit_vienna/failed_leads.jsonl"
                    with open(fallback_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(fallback_data) + "\n")
                    logger.info(f"Saved failed order confirmation locally: {fallback_path}")
                except Exception as fe:
                    logger.critical(f"Could not save offline confirmation fallback: {fe}")

        task = asyncio.create_task(submit_confirmation())
        self.pending_tasks.append(task)
        return "Order confirmation initiated in the background."

    @function_tool
    async def flag_order_issue_in_erp(self, context: RunContext, issue_description: str) -> str:
        """Call this tool if there is an issue with the order (e.g. wrong address, amount dispute, customer cancels, or other issues).
        This creates a support ticket in Frappe ERP via the MCP server.
        
        Args:
            issue_description: Description of the issue or reason for the ticket
        """
        import asyncio
        self.call_outcome = "Issue/Cancellation"
        pe_id = self.order_details.get("patient_encounter") or ""
        cust_name = self.order_details.get("customer_name") or "Unknown Customer"
        phone = self.caller_phone
        
        ticket_subject = f"Issue: {issue_description[:50]}"
        ticket_desc = (
            f"Customer Phone: {phone}\n"
            f"Patient Encounter: {pe_id}\n"
            f"Issue Details: {issue_description}"
        )
        
        conversation_id = self.room_name or "Unknown_Room"
        conversation_url_base = self.order_details.get("conversation_url") or os.getenv("CONVERSATION_URL", "https://telephony.sriaas.com/conversations")
        if conversation_url_base.endswith("/"):
            conversation_url_base = conversation_url_base[:-1]
        conversation_url = f"{conversation_url_base}/{conversation_id}"
        
        args = {
            "subject": ticket_subject,
            "description": ticket_desc,
            "patient_encounter": pe_id,
            "priority": "Medium",
            "issue_type": "Order_conf_tickets",
            "conversation_id": conversation_id,
            "conversation_url": conversation_url
        }
        
        async def submit_ticket():
            try:
                result = await call_mcp_tool("mcp_create_support_ticket", args)
                logger.info(f"MCP support ticket creation succeeded: {result}")
            except Exception as e:
                logger.error(f"Failed to create support ticket in ERP: {e}")
                import json
                fallback_data = {
                    "action": "create_ticket",
                    "arguments": args,
                    "timestamp": datetime.datetime.now().isoformat()
                }
                try:
                    fallback_path = "/home/vishal/livekit_vienna/failed_leads.jsonl"
                    with open(fallback_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(fallback_data) + "\n")
                except Exception as fe:
                    logger.critical(f"Could not save offline ticket fallback: {fe}")

        task = asyncio.create_task(submit_ticket())
        self.pending_tasks.append(task)
        return "Support ticket registration initiated in the background."


async def generate_summary(transcript: str) -> str:
    if not transcript.strip():
        return "No conversation recorded."
    try:
        from livekit.plugins import google
        from livekit.agents import ChatContext
        
        model_name = os.getenv("GEMINI_LIVE_MODEL")
        if not model_name:
            model_name = "gemini-2.5-flash"
        elif "native-audio" in model_name:
            model_name = "gemini-2.5-flash"
            
        logger.info(f"Initializing text LLM {model_name} for call summarization...")
        summary_llm = google.LLM(
            model=model_name,
            vertexai=True,
            location=os.getenv("VERTEX_LOCATION", "us-central1"),
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
        )
        
        summary_ctx = ChatContext()
        summary_ctx.add_message(
            role="system", 
            content=(
                "Summarize the following Sriyas order confirmation phone call transcript in 2-3 concise sentences in English. "
                "Outline whether the order was confirmed, canceled, or if there was an issue, and mention any key details (e.g. address change, medicines)."
            )
        )
        summary_ctx.add_message(role="user", content=transcript)
        
        stream = await summary_llm.chat(chat_ctx=summary_ctx)
        summary_text = ""
        async for text in stream.to_str_iterable():
            summary_text += text
        logger.info(f"Generated call summary: {summary_text.strip()}")
        return summary_text.strip()
    except Exception as e:
        logger.error(f"Failed to generate summary using LLM: {e}")
        return "Summary generation failed."


async def save_call_log_to_erp(assistant: Assistant, transcript: str, summary: str, duration: float):
    pe_id = assistant.order_details.get("patient_encounter") or ""
    phone = assistant.caller_phone
    status = assistant.call_outcome
    
    args = {
        "patient_encounter": pe_id,
        "phone": phone,
        "transcript": transcript,
        "summary": summary,
        "status": status,
        "duration": int(duration)
    }
    
    try:
        result = await call_mcp_tool("mcp_save_call_log", args)
        logger.info(f"Successfully synced call log to Frappe: {result}")
    except Exception as e:
        logger.error(f"Failed to sync call log to Frappe: {e}")
        import json
        fallback_data = {
            "action": "save_call_log",
            "patient_encounter": pe_id,
            "phone": phone,
            "transcript": transcript,
            "summary": summary,
            "status": status,
            "duration": int(duration),
            "timestamp": datetime.datetime.now().isoformat()
        }
        try:
            fallback_path = "/home/vishal/livekit_vienna/failed_call_logs.jsonl"
            with open(fallback_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(fallback_data) + "\n")
            logger.info(f"Saved failed call log locally to {fallback_path}")
        except Exception as fe:
            logger.critical(f"Could not save offline call log fallback: {fe}")


def prewarm(proc: JobProcess):
    """Prewarm function to load Silero VAD for low latency Voice Activity Detection."""
    from livekit.plugins import silero
    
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
        
    logger.info("✅ Silero VAD loaded successfully.")


async def entrypoint(ctx: JobContext):
    """Main entrypoint for the outbound order confirmation voice agent."""
    
    ctx.log_context_fields = {
        "room": ctx.room.name,
    }

    # Setup Google Cloud credentials
    if not os.getenv("GOOGLE_APPLICATION_CREDENTIALS") and os.path.exists("creds.json"):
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

    # Enforce platform choice (Vertex AI)
    use_vertex = True
    model_name = os.getenv("GEMINI_LIVE_MODEL")
    if not model_name:
        if use_vertex:
            model_name = "gemini-live-2.5-flash-native-audio"
        else:
            model_name = "gemini-2.5-flash-native-audio-preview-12-2025"

    if use_vertex:
        vertex_location = os.getenv("VERTEX_LOCATION", "us-central1")
        logger.info(f"Configuring Gemini Live RealtimeModel using Vertex AI ({vertex_location}) with model {model_name}")
        model = realtime.RealtimeModel(
            model=model_name,
            voice="Aoede",
            vertexai=True,
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=vertex_location,
            temperature=0.8,
        )
    else:
        logger.info(f"Configuring Gemini Live RealtimeModel using Gemini Developer API with model {model_name}")
        model = realtime.RealtimeModel(
            model=model_name,
            voice="Aoede",
            api_key=os.getenv("GOOGLE_API_KEY"),
            temperature=0.8,
        )

    # Connect to room first so we can see remote participants!
    await ctx.connect()

    # Wait for the SIP participant to join the room (up to 45 seconds)
    import asyncio
    caller_phone = None
    sip_participant = None
    logger.info("Waiting for SIP participant to join the room...")
    for _ in range(450):
        if ctx.room.remote_participants:
            for p in ctx.room.remote_participants.values():
                identity = p.identity
                if identity.startswith("sip_"):
                    sip_participant = p
                    caller_phone = identity.replace("sip_", "")
                    if caller_phone.startswith("00"):
                        caller_phone = "+" + caller_phone[2:]
                    break
                elif identity.startswith("+") or identity.isdigit():
                    caller_phone = identity
                    sip_participant = p
                    break
            if sip_participant:
                break
        await asyncio.sleep(0.1)

    # Fallback: Extract phone number from the room name pattern
    if not caller_phone and ctx.room.name:
        match = re.search(r'livekit_demo_(\d+)_', ctx.room.name)
        if match:
            raw_phone = match.group(1)
            if raw_phone.startswith("00"):
                caller_phone = "+" + raw_phone[2:]
            else:
                caller_phone = "+" + raw_phone

    # Resolve dynamic parameters from participant attributes or metadata
    encounter_record = None
    if sip_participant:
        attrs = sip_participant.attributes
        if attrs and any(k in attrs for k in ["customer_name", "amount", "delivery_address", "address", "patient_encounter"]):
            logger.info(f"Using dynamic attributes from SIP participant: {attrs}")
            encounter_record = {
                "phone": caller_phone or attrs.get("phone", "Unknown"),
                "patient_encounter": attrs.get("patient_encounter", ""),
                "customer_name": attrs.get("customer_name", "Sriyas Customer"),
                "items": attrs.get("items", "Ayurvedic Treatment Pack"),
                "amount": attrs.get("amount", "0"),
                "advance_paid_amount": attrs.get("advance_paid_amount", "0"),
                "delivery_address": attrs.get("delivery_address", attrs.get("address", ""))
            }
        
        if not encounter_record and sip_participant.metadata:
            try:
                import json
                meta = json.loads(sip_participant.metadata)
                if isinstance(meta, dict) and any(k in meta for k in ["customer_name", "amount", "delivery_address", "address", "patient_encounter"]):
                    logger.info(f"Using dynamic metadata from SIP participant: {meta}")
                    encounter_record = {
                        "phone": caller_phone or meta.get("phone", "Unknown"),
                        "patient_encounter": meta.get("patient_encounter", ""),
                        "customer_name": meta.get("customer_name", "Sriyas Customer"),
                        "items": meta.get("items", "Ayurvedic Treatment Pack"),
                        "amount": meta.get("amount", "0"),
                        "advance_paid_amount": meta.get("advance_paid_amount", "0"),
                        "delivery_address": meta.get("delivery_address", meta.get("address", ""))
                    }
            except Exception:
                pass

    # Fallback: Search encounter queue database if not resolved dynamically
    if not encounter_record:
        queue_path = "encounter_queue.json"
        if not os.path.exists(queue_path):
            queue_path = "/home/vishal/livekit_vienna/main gemini live/encounter_queue.json"
        if not os.path.exists(queue_path):
            queue_path = "/home/vishal/livekit_vienna/Vienna-main/encounter_queue.json"
            
        if os.path.exists(queue_path):
            try:
                import json
                with open(queue_path, "r", encoding="utf-8") as f:
                    queue_data = json.load(f)
                
                clean_caller = clean_phone_number(caller_phone)
                logger.info(f"Searching encounter queue for clean phone: {clean_caller}")
                for record in queue_data:
                    clean_rec_phone = clean_phone_number(record.get("phone", ""))
                    if clean_caller and clean_rec_phone and (clean_caller[-10:] == clean_rec_phone[-10:]):
                        encounter_record = record.copy()
                        logger.info(f"Matched encounter record from queue: {record}")
                        break
            except Exception as e:
                logger.error(f"Failed to read/parse encounter queue: {e}")

    # Fallback if no matching record is found in queue
    if not encounter_record:
        logger.warning(f"No match found for phone {caller_phone} in encounter queue. Using generic details.")
        encounter_record = {
            "phone": caller_phone or "Unknown",
            "patient_encounter": "",
            "customer_name": "Sriyas Customer",
            "items": "Ayurvedic Treatment Pack",
            "amount": "the specified amount",
            "delivery_address": "your registered address"
        }

    # Initialize telephony noise cancellation if available
    nc = None
    try:
        from livekit.plugins import noise_cancellation
        nc = noise_cancellation.BVCTelephony()
        logger.info("Enabling BVCTelephony noise cancellation.")
    except Exception as e:
        logger.warning(f"Could not load noise cancellation plugin: {e}")

    # Set up voice AI pipeline with Gemini Live Realtime model
    session = AgentSession(
        llm=model,
        vad=ctx.proc.userdata.get("vad"),
        turn_handling=TurnHandlingOptions(
            endpointing={"mode": "dynamic", "min_delay": 0.3},
        ),
    )

    # Metrics collection
    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        summary = usage_collector.get_summary()
        logger.info(f"Usage: {summary}")
        
        # 1. Format the transcript from the session's chat context
        transcript_lines = []
        try:
            for msg in session.history.messages():
                if msg.role == "system":
                    continue
                role_label = "Customer" if msg.role == "user" else "Anjali"
                content = msg.text_content
                if content:
                    transcript_lines.append(f"{role_label}: {content}")
        except Exception as te:
            logger.error(f"Error formatting transcript: {te}")
            
        transcript = "\n".join(transcript_lines)
        
        # 2. Calculate duration
        duration = 0.0
        if hasattr(assistant, "start_time"):
            duration = (datetime.datetime.now() - assistant.start_time).total_seconds()
            
        # 3. Generate summary and save to ERP
        if transcript.strip():
            logger.info("Generating call summary and saving call log...")
            call_summary = await generate_summary(transcript)
            try:
                await save_call_log_to_erp(assistant, transcript, call_summary, duration)
            except Exception as se:
                logger.error(f"Error saving call log to ERP: {se}")
        else:
            logger.warning("No conversation transcript recorded; skipping log sync.")

        if hasattr(assistant, "pending_tasks") and assistant.pending_tasks:
            logger.info(f"Awaiting {len(assistant.pending_tasks)} pending CRM/MCP tasks on shutdown...")
            await asyncio.gather(*assistant.pending_tasks, return_exceptions=True)

    ctx.add_shutdown_callback(log_usage)

    # Start session
    assistant = Assistant(caller_phone=caller_phone, order_details=encounter_record, room_name=ctx.room.name)
    await session.start(
        agent=assistant,
        room=ctx.room,
        room_input_options=RoomInputOptions(
            video_enabled=True,
            noise_cancellation=nc
        ),
    )

    # Trigger agent outbound greeting
    cust_name = encounter_record.get("customer_name", "Sriyas Customer")
    await session.generate_reply(
        instructions=(
            f"The call has just connected. Immediately say 'Namashkar' and ask "
            f"'Kya main {cust_name} ji se baat kar rahi hoon?' to verify if you are speaking with the correct customer."
        )
    )


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))
