"""
core/sleep/tools.py — LLM tool definitions for sleep processes.
"""

import json
from typing import List, Dict, Any, Optional


def get_diary_analysis_tools() -> List[Dict]:
    tools = [
        {"type": "function", "function": {
            "name": "add_memory_chunk",
            "description": "Keep a lasting meaningful autobiographical event or reflection, not a fact about another person.",
            "parameters": {"type": "object", "properties": {
                "title": {"type": "string"}, "content_md": {"type": "string"},
                "importance": {"type": "number", "minimum": 0, "maximum": 1}},
                "required": ["title", "content_md", "importance"]}}},
        {"type": "function", "function": {
            "name": "update_memory_chunk",
            "description": "Consolidate or correct a matching memory while preserving older observations as historical where meaningful.",
            "parameters": {"type": "object", "properties": {
                "chunk_id": {"type": "string"}, "title": {"type": "string"},
                "content_md": {"type": "string"},
                "importance": {"type": "number", "minimum": 0, "maximum": 1}},
                "required": ["chunk_id", "content_md"]}}},
        {"type": "function", "function": {
            "name": "delete_memory_chunk",
            "description": "Deactivate only a demonstrated inaccurate or duplicate memory. A changed feeling is not a reason to erase an earlier experience.",
            "parameters": {"type": "object", "properties": {
                "chunk_id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["chunk_id", "reason"]}}},
    ]
    for tool in tools:
        params = tool["function"]["parameters"]
        params["properties"]["source_ids"] = {
            "type": "array", "items": {"type": "integer"},
            "description": "Exact IDs of new diary evidence that supports this change."}
        params["required"].append("source_ids")
        if tool["function"]["name"] != "delete_memory_chunk":
            params["properties"]["event_start"] = {"type": "string",
                "description": "Only if supported, exact YYYY-MM-DD from possible_event_dates; omit when uncertain."}
            params["properties"]["event_end"] = {"type": "string",
                "description": "End of event date span, only when supported; otherwise omit."}
    return tools


def get_diary_analysis_tool_names() -> List[str]:
    return ["add_memory_chunk", "update_memory_chunk", "delete_memory_chunk"]


def get_dialog_summarization_tools() -> List[Dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "save_dialog_summary",
                "description": "Save a summary of a dialog to the context buffer. "
                               "After this, the old messages will be removed. "
                               "Call this only when there are enough messages to justify summarization.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat_id": {
                            "type": "string",
                            "description": "The chat_id of the dialog being summarized"
                        },
                        "summary_text": {
                            "type": "string",
                            "description": "A concise summary of the dialog (2-4 sentences), "
                                           "written as Mila in the first person: neutral and factual, "
                                           "no slang or emotional embellishment. Include key topics and "
                                           "decisions. Do not add a date or period prefix — the code "
                                           "prepends it."
                        },
                        "message_count": {
                            "type": "integer",
                            "description": "How many messages were summarized"
                        }
                    },
                    "required": ["chat_id", "summary_text", "message_count"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "skip_dialog",
                "description": "Skip this dialog — not enough messages to summarize or dialog is not ready.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat_id": {
                            "type": "string",
                            "description": "The chat_id of the dialog to skip"
                        },
                        "reason": {
                            "type": "string",
                            "description": "Reason for skipping"
                        }
                    },
                    "required": ["chat_id", "reason"]
                }
            }
        }
    ]


def get_dialog_summarization_tool_names() -> List[str]:
    return ["save_dialog_summary", "skip_dialog"]


def get_user_fact_extraction_tools() -> List[Dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "add_user_fact",
                "description": "Add a long-term fact about a user to their memory. "
                               "Only store facts that are genuinely important for long-term relationship. "
                               "For group chats, ensure the user_id matches the author of the message.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "user_id": {
                            "type": "string",
                            "description": "The exact full Telegram user_id this fact "
                                           "belongs to (copy it from the [user_id] prefix; "
                                           "never truncate it)"
                        },
                        "content": {
                            "type": "string",
                            "description": "The fact to remember. Be specific and factual."
                        },
                        "importance": {
                            "type": "number",
                            "description": "Importance level from 0.0 (trivial) to 1.0 (critical)",
                            "minimum": 0.0,
                            "maximum": 1.0
                        },
                        "source_ids": {
                            "type": "array", "items": {"type": "string"}, "minItems": 1,
                            "description": "Exact original chunk IDs that support this fact."
                        },
                        "source_chat_id": {
                            "type": "string",
                            "description": "The chat_id where this fact was learned"
                        }
                    },
                    "required": ["user_id", "content", "importance", "source_chat_id", "source_ids"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "skip_user_fact_extraction",
                "description": "Skip fact extraction for this dialog — no meaningful facts found.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat_id": {
                            "type": "string",
                            "description": "The chat_id being analyzed"
                        },
                        "reason": {
                            "type": "string",
                            "description": "Why no facts were extracted"
                        }
                    },
                    "required": ["chat_id", "reason"]
                }
            }
        }
    ]


def get_user_fact_extraction_tool_names() -> List[str]:
    return ["add_user_fact", "skip_user_fact_extraction"]


def get_verification_tools() -> List[Dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "approve_changes",
                "description": "Approve the changes made by the generation LLM. "
                               "Call this only if the changes are correct, relevant, and well-formed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "process_type": {
                            "type": "string",
                            "enum": ["diary_analysis", "dialog_summarization", "user_fact_extraction"],
                            "description": "Which process's changes are being approved"
                        },
                        "notes": {
                            "type": "string",
                            "description": "Any notes about the approval"
                        }
                    },
                    "required": ["process_type", "notes"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "reject_changes",
                "description": "Reject the changes and request a new iteration. "
                               "Call this if the changes contain errors, are irrelevant, or poorly formed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "process_type": {
                            "type": "string",
                            "enum": ["diary_analysis", "dialog_summarization", "user_fact_extraction"],
                            "description": "Which process's changes are being rejected"
                        },
                        "reason": {
                            "type": "string",
                            "description": "Detailed explanation of why the changes are rejected"
                        },
                        "correction_hint": {
                            "type": "string",
                            "description": "Optional hint for what to do differently"
                        }
                    },
                    "required": ["process_type", "reason"]
                }
            }
        }
    ]


def get_verification_tool_names() -> List[str]:
    return ["approve_changes", "reject_changes"]
