import sqlite3
import datetime
import json
import os
import asyncio
from pathlib import Path
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Header
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.api.auth_utils import get_current_user, require_admin
from src.api.database import DB_PATH, get_db_connection

router = APIRouter()

# Resolve paths
project_root = Path(__file__).resolve().parent.parent.parent.parent

# Pydantic models for admin edits
class SettingsUpdate(BaseModel):
    is_public: str
    start_time: str
    end_time: str
    override_enabled: str

class SectionUpdate(BaseModel):
    title: str
    content: str
    draft_content: Optional[str] = None
    is_published: int
    publish_now: bool = False

class SectionReorder(BaseModel):
    section_ids: List[str]

class TeamMemberUpdate(BaseModel):
    id: Optional[int] = None
    name: str
    role: str
    email: str
    avatar_url: str = ""
    display_order: int = 1


# Helper function to check if documentation is currently public
def is_docs_public_now() -> tuple:
    """
    Checks settings to see if public access is currently allowed.
    Returns (is_allowed: bool, settings_dict: dict)
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM docs_settings")
    rows = cursor.fetchall()
    conn.close()
    
    settings = {row["key"]: row["value"] for row in rows}
    
    is_public = settings.get("is_public", "0") == "1"
    override_enabled = settings.get("override_enabled", "0") == "1"
    start_time = settings.get("start_time", "2026-06-10 00:00:00")
    end_time = settings.get("end_time", "2026-06-14 23:59:59")
    
    if not is_public:
        return False, settings
        
    if override_enabled:
        return True, settings
        
    # Check scheduled window
    current_time_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if start_time <= current_time_str <= end_time:
        return True, settings
        
    return False, settings


# 1. Page router to serve docs.html at {app_base_url}/docs
@router.get("/docs", response_class=HTMLResponse)
async def serve_docs_page():
    docs_path = project_root / "frontend" / "docs.html"
    if not docs_path.exists():
        raise HTTPException(status_code=404, detail="docs.html template file not found.")
    with docs_path.open("r", encoding="utf-8") as f:
        return f.read()


# 2. Get active configurations (visible to everyone so countdown shows correct dates)
@router.get("/api/docs/config")
async def get_docs_config():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM docs_settings")
        rows = cursor.fetchall()
        conn.close()
        
        settings = {row["key"]: row["value"] for row in rows}
        is_allowed, _ = is_docs_public_now()
        
        return {
            "status": "success",
            "is_public_now": is_allowed,
            "config": settings
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 3. Get all sections
@router.get("/api/docs/sections")
async def get_sections(authorization: Optional[str] = Header(None)):
    is_admin = False
    
    # Check if admin session is active
    if authorization and authorization.startswith("Bearer "):
        try:
            user = get_current_user(authorization)
            if user and user.get("role") == "admin":
                is_admin = True
        except Exception:
            pass # Treat as non-admin if token is invalid
            
    if not is_admin:
        is_allowed, settings = is_docs_public_now()
        if not is_allowed:
            return JSONResponse(
                status_code=403,
                content={
                    "status": "locked",
                    "message": "Access restricted. Documentation is currently locked.",
                    "config": settings
                }
            )
            
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        if is_admin:
            cursor.execute("SELECT * FROM docs_sections ORDER BY display_order ASC")
        else:
            cursor.execute("SELECT section_id, title, content, display_order, category, last_updated FROM docs_sections WHERE is_published = 1 ORDER BY display_order ASC")
            
        rows = cursor.fetchall()
        conn.close()
        
        sections = [dict(row) for row in rows]
        return {
            "status": "success",
            "role": "admin" if is_admin else "visitor",
            "data": sections
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 4. Update section content (Admin only)
@router.post("/api/docs/sections/{section_id}")
async def update_section(section_id: str, section: SectionUpdate, user: dict = Depends(require_admin)):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Verify section exists
        cursor.execute("SELECT section_id FROM docs_sections WHERE section_id = ?", (section_id,))
        if not cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=404, detail="Section not found.")
            
        current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        if section.publish_now:
            # Publish draft straight to live
            cursor.execute("""
                UPDATE docs_sections 
                SET title = ?, content = ?, draft_content = ?, is_published = ?, last_updated = ? 
                WHERE section_id = ?
            """, (section.title, section.content, None, section.is_published, current_time, section_id))
        else:
            # Save draft only, keep original content unchanged
            cursor.execute("""
                UPDATE docs_sections 
                SET title = ?, draft_content = ?, is_published = ?, last_updated = ? 
                WHERE section_id = ?
            """, (section.title, section.draft_content, section.is_published, current_time, section_id))
            
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Section updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 5. Reorder sections (Admin only)
@router.post("/api/docs/sections/reorder")
async def reorder_sections(payload: SectionReorder, user: dict = Depends(require_admin)):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        for idx, sec_id in enumerate(payload.section_ids):
            # Display order is multiples of 10 for easy interleaving
            cursor.execute("UPDATE docs_sections SET display_order = ? WHERE section_id = ?", ((idx + 1) * 10, sec_id))
            
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Sections reordered successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 6. Update general settings (Admin only)
@router.post("/api/docs/settings")
async def update_settings(settings: SettingsUpdate, user: dict = Depends(require_admin)):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("INSERT OR REPLACE INTO docs_settings (key, value) VALUES ('is_public', ?)", (settings.is_public,))
        cursor.execute("INSERT OR REPLACE INTO docs_settings (key, value) VALUES ('start_time', ?)", (settings.start_time,))
        cursor.execute("INSERT OR REPLACE INTO docs_settings (key, value) VALUES ('end_time', ?)", (settings.end_time,))
        cursor.execute("INSERT OR REPLACE INTO docs_settings (key, value) VALUES ('override_enabled', ?)", (settings.override_enabled,))
        
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Settings updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 7. Get team list
@router.get("/api/docs/team")
async def get_team(authorization: Optional[str] = Header(None)):
    is_admin = False
    
    # Check if admin session is active
    if authorization and authorization.startswith("Bearer "):
        try:
            user = get_current_user(authorization)
            if user and user.get("role") == "admin":
                is_admin = True
        except Exception:
            pass
            
    if not is_admin:
        is_allowed, settings = is_docs_public_now()
        if not is_allowed:
            return JSONResponse(
                status_code=403,
                content={
                    "status": "locked",
                    "message": "Access restricted. Team members are currently locked.",
                    "config": settings
                }
            )
            
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM docs_team ORDER BY display_order ASC")
        rows = cursor.fetchall()
        conn.close()
        
        team = [dict(row) for row in rows]
        return {
            "status": "success",
            "data": team
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 8. Add or edit team member (Admin only)
@router.post("/api/docs/team")
async def update_team_member(member: TeamMemberUpdate, user: dict = Depends(require_admin)):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        if member.id:
            # Edit existing
            cursor.execute("""
                UPDATE docs_team 
                SET name = ?, role = ?, email = ?, avatar_url = ?, display_order = ? 
                WHERE id = ?
            """, (member.name, member.role, member.email, member.avatar_url, member.display_order, member.id))
        else:
            # Insert new
            cursor.execute("""
                INSERT INTO docs_team (name, role, email, avatar_url, display_order) 
                VALUES (?, ?, ?, ?, ?)
            """, (member.name, member.role, member.email, member.avatar_url, member.display_order))
            
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Team member saved successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 9. Delete team member (Admin only)
@router.delete("/api/docs/team/{member_id}")
async def delete_team_member(member_id: int, user: dict = Depends(require_admin)):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM docs_team WHERE id = ?", (member_id,))
        conn.commit()
        conn.close()
        
        return {"status": "success", "message": "Team member deleted successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 10. Live sync stats from the DB
@router.get("/api/docs/live-stats")
async def get_live_stats():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # 1. Total unique organizations registered
        cursor.execute("SELECT COUNT(*) FROM users")
        total_users = cursor.fetchone()[0]
        
        # 2. Total physical units in warehouse
        cursor.execute("SELECT SUM(stock) FROM inventory")
        total_stock = cursor.fetchone()[0] or 0
        
        # 3. Total unique SKUs
        cursor.execute("SELECT COUNT(*) FROM inventory")
        total_skus = cursor.fetchone()[0]
        
        # 4. Total forecast intervals calculated
        cursor.execute("SELECT COUNT(*) FROM forecasts")
        total_forecasts = cursor.fetchone()[0]
        
        # 5. Total state-sovereign chat interactions
        cursor.execute("SELECT COUNT(*) FROM chat_history")
        total_chats = cursor.fetchone()[0]
        
        conn.close()
        
        return {
            "status": "success",
            "stats": {
                "total_users": total_users,
                "total_skus": total_skus,
                "total_units": total_stock,
                "total_forecasts": total_forecasts,
                "total_chats": total_chats,
                "system_uptime": "99.98%",
                "service_status": "Operational"
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class HelpChatRequest(BaseModel):
    message: str
    history: List[dict] = []

@router.post("/api/docs/chat")
async def docs_chat(request: HelpChatRequest, authorization: Optional[str] = Header(None)):
    is_admin = False
    is_logged_in = False
    
    # Check if session is active
    if authorization and authorization.startswith("Bearer "):
        try:
            user = get_current_user(authorization)
            if user:
                is_logged_in = True
                if user.get("role") == "admin":
                    is_admin = True
        except Exception:
            pass # Treat as guest if token is invalid
            
    if not is_logged_in and not is_admin:
        is_allowed, settings = is_docs_public_now()
        if not is_allowed:
            return JSONResponse(
                status_code=403,
                content={
                    "status": "locked",
                    "message": "Access restricted. AI Guide is locked. Please sign in to ask questions.",
                    "config": settings
                }
            )

    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT title, content, category FROM docs_sections WHERE is_published = 1 ORDER BY display_order ASC")
        rows = cursor.fetchall()
        conn.close()
        
        context_parts = []
        for row in rows:
            context_parts.append(f"SECTION: {row['title']} (Category: {row['category']})\n{row['content']}\n---")
        
        docs_context = "\n".join(context_parts)
        
        system_prompt = f"""You are the StockSense AI Guide, an intelligent, extremely helpful and professional customer success companion for StockSense AI.
Your sole job is to answer questions about StockSense AI's features, operations, forecasting strategies, tech stack, and roadmap using the provided Application Documentation Context below.

Application Documentation Context:
{docs_context}

Guidelines:
1. Be concise, friendly, and highly professional.
2. Use markdown formatting (bolding, lists, code snippets) to make answers easily scannable and beautiful.
3. If the user asks how to do something (e.g. "How do I change the Forecasting Strategy?"), provide step-by-step guidance based on the documentation. Specify that they should go to the dashboard's configuration/settings panel, and detail the differences between Conservative, Balanced, and Aggressive models.
4. If a question is not covered in the context, politely explain that you are a guide for StockSense AI and can only answer questions about the app's features and operations, but offer any general business or forecasting context that might be helpful.
5. Keep answers under 3-4 structural points or a couple of short paragraphs. Do not hallucinate URLs, features, or team members not in the documentation context.
"""
        messages = [{"role": "system", "content": system_prompt}]
        for msg in request.history[-5:]: # last 5 messages for safety
            messages.append({"role": msg.get("role"), "content": msg.get("content")})
        messages.append({"role": "user", "content": request.message})
        
        env = os.environ.get("DEPLOYMENT_ENV", "local").lower()

        def _build_docs_fallback_answer(user_query: str, doc_rows: list) -> str:
            q_lower = (user_query or "").lower()

            if any(k in q_lower for k in ("profile", "picture", "avatar", "photo", "logo")):
                return (
                    "**Changing Your Profile Picture / Organization Logo**\n\n"
                    "1. Open **Settings** from the top navigation bar (you'll land on the **Organization** tab).\n"
                    "2. Under **Organization Logo**, click **Choose File** and select a JPG, PNG, or GIF image (max 2MB, recommended 256×256px).\n"
                    "3. Click **Save Changes** in the top-right corner of Settings to update your profile avatar across the header and app."
                )
            if any(k in q_lower for k in ("strategy", "conservative", "balanced", "aggressive")):
                return (
                    "**Changing Your Forecasting Strategy**\n\n"
                    "1. Open **Settings** from the top navigation bar and select the **AI Engine** tab.\n"
                    "2. Choose between **Conservative** (higher safety buffers, minimal stockout risk), "
                    "**Balanced** (optimal trade-off between cash flow and availability), or "
                    "**Aggressive** (leaner stock, higher sales velocity).\n"
                    "3. Click **Save Changes** to apply the strategy across forecasts and replenishment alerts."
                )
            if any(k in q_lower for k in ("service level", "safety stock", "safety buffer", "rop", "reorder point")):
                return (
                    "**Configuring Target Service Level & Safety Buffer**\n\n"
                    "1. Go to **Settings → AI Engine → Target Service Level & Safety Buffer**.\n"
                    "2. Pick **90% Lean**, **95% Standard**, **98% High**, or **99% Ultra Secure**.\n"
                    "3. Click **Save Changes** to recalculate dynamic reorder points (`SS = Z × √(Lead Time) × σ_demand`) across your inventory."
                )
            if any(k in q_lower for k in ("alert", "weekly report", "pdf", "notification")):
                return (
                    "**Managing Alerts & Weekly PDF Reports**\n\n"
                    "Open **Settings → Alerts** to toggle **Critical Stockout Alerts** (warns when items fall below 5 days of stock) "
                    "or click **Generate PDF** under **Weekly Report** to download an AI forecast summary."
                )
            if "shap" in q_lower or "driver" in q_lower:
                return (
                    "**Understanding SHAP Demand Drivers**\n\n"
                    "SHAP (SHapley Additive exPlanations) breaks down why Prophet predicts a demand spike or dip — "
                    "showing the exact unit impact of upcoming public holidays, weekend seasonality, and recent sales momentum "
                    "inside the **Demand Drivers** card on your Dashboard."
                )
            if "csv" in q_lower or "upload" in q_lower:
                return (
                    "**Uploading Inventory & Sales CSV Data**\n\n"
                    "1. Click **Upload CSV** in the top navigation bar.\n"
                    "2. Drop or select your sales history CSV (dates, SKUs, product names, quantities, prices).\n"
                    "3. Review the staging preview and confirm to train Prophet forecasts and refresh all Dashboard, Inventory, and Financials metrics."
                )
            if any(k in q_lower for k in ("privacy", "security", "sqlite", "sha-256", "password", "delete")):
                return (
                    "**Privacy, Security & Data Custody**\n\n"
                    "StockSense AI stores your inventory and forecasts locally in an isolated **SQLite** database with **SHA-256** credential hashing and JWT authentication. "
                    "You can also purge or reset workspace data anytime under **Settings → Danger Zone**."
                )

            stop_words = {"how", "what", "when", "where", "why", "the", "and", "for", "with", "can", "you", "use", "change", "set", "edit", "update", "make", "get", "app", "stocksense", "does", "work"}
            tokens = [w for w in q_lower.replace("?", "").split() if len(w) > 2 and w not in stop_words]
            best_row = None
            best_score = 0
            for r in doc_rows:
                hay = f"{r['title']} {r['category']} {r['content']}".lower()
                score = sum(1 for t in tokens if t in hay)
                if score > best_score:
                    best_score = score
                    best_row = r
            if best_row and best_score >= 2:
                snippet = (best_row["content"] or "").strip()
                if len(snippet) > 650:
                    snippet = snippet[:647].rsplit(" ", 1)[0] + "..."
                return f"**{best_row['title']}**\n\n{snippet}"
            return (
                "**StockSense AI Guide**\n\n"
                "I can help you with:\n"
                "• **Profile & Organization**: **Settings → Organization** (logo, store name, currency, region)\n"
                "• **Forecasting & Safety Stock**: **Settings → AI Engine** (strategy & service level)\n"
                "• **Alerts & PDF Reports**: **Settings → Alerts**\n"
                "• **Data Upload**: Click **Upload CSV** in the top navigation bar"
            )

        if env == "production":
            try:
                from groq import Groq
            except ImportError:
                Groq = None

            api_key = os.environ.get("GROQ_API_KEY")
            if Groq is not None and api_key:
                client = Groq(api_key=api_key)

                def groq_stream_generator():
                    models_to_try = []
                    for m in [os.environ.get("GROQ_GUIDE_MODEL", "llama-3.1-8b-instant"), "llama-3.3-70b-versatile", "gemma2-9b-it"]:
                        if m and m not in models_to_try:
                            models_to_try.append(m)
                    streamed_any = False
                    for groq_model in models_to_try:
                        try:
                            response = client.chat.completions.create(
                                messages=messages,
                                model=groq_model,
                                temperature=0.3,
                                max_tokens=600,
                                stream=True
                            )
                            for chunk in response:
                                content = chunk.choices[0].delta.content
                                if content:
                                    streamed_any = True
                                    yield f"data: {json.dumps({'token': content})}\n\n"
                            if streamed_any:
                                yield "data: [DONE]\n\n"
                                return
                        except Exception:
                            if streamed_any:
                                yield "data: [DONE]\n\n"
                                return
                    fallback_text = _build_docs_fallback_answer(request.message, rows)
                    for word in fallback_text.split(" "):
                        yield f"data: {json.dumps({'token': word + ' '})}\n\n"
                    yield "data: [DONE]\n\n"

                return StreamingResponse(groq_stream_generator(), media_type="text/event-stream")

        # Local/offline mode or missing Groq credentials: try Ollama, else docs fallback
        try:
            import ollama
        except ImportError:
            ollama = None

        if ollama is not None:
            def ollama_safe_stream_generator():
                try:
                    response = ollama.chat(
                        model='llama3.1',
                        messages=messages,
                        stream=True
                    )
                    for chunk in response:
                        content = chunk['message']['content']
                        if content:
                            yield f"data: {json.dumps({'token': content})}\n\n"
                    yield "data: [DONE]\n\n"
                except Exception:
                    fallback_text = _build_docs_fallback_answer(request.message, rows)
                    for word in fallback_text.split(" "):
                        yield f"data: {json.dumps({'token': word + ' '})}\n\n"
                    yield "data: [DONE]\n\n"

            return StreamingResponse(ollama_safe_stream_generator(), media_type="text/event-stream")

        def docs_fallback_stream_generator():
            fallback_text = _build_docs_fallback_answer(request.message, rows)
            for word in fallback_text.split(" "):
                yield f"data: {json.dumps({'token': word + ' '})}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(docs_fallback_stream_generator(), media_type="text/event-stream")

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
