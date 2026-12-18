"""Telegram bot (aiogram 3) — commands and conversational flows.

The bot itself never talks to storage's lock-guarded internals directly
except through Storage's public async methods; CPM crediting is delegated
to cpm_engine so bot.py and app.py can't drift into different business
logic for the same operation.
"""
from __future__ import annotations

import html as _html
import logging
import random
import re
import string
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    TelegramObject,
    WebAppInfo,
)

from models import (
    STATS_TZ,
    AdminRequestStatus,
    CountedStatus,
    CPMMode,
    Role,
    WithdrawMethod,
    WithdrawStatus,
    effective_ad_count,
)
from storage import InsufficientBalanceError
from validators import bd_mobile_validation_error, normalize_bd_mobile_number

logger = logging.getLogger("bot")

TRAFFIC_PLATFORMS = [
    ("telegram", "Telegram"),
    ("youtube", "YouTube"),
    ("facebook", "Facebook"),
    ("tiktok", "TikTok"),
    ("other", "Other"),
]


class NewLinkStates(StatesGroup):
    waiting_for_url = State()


class TrafficSourceStates(StatesGroup):
    """An Admin can hold several traffic sources at once and add/edit/
    remove them at any time, so this flow branches into an "add a new
    one" path and an "edit an existing one" path rather than a single
    platform->url sequence.
    """

    waiting_for_new_platform = State()
    waiting_for_new_url = State()
    waiting_for_edit_platform = State()
    waiting_for_edit_url = State()


class WithdrawStates(StatesGroup):
    waiting_for_method = State()
    waiting_for_account = State()
    waiting_for_amount = State()


class AdminRequestStates(StatesGroup):
    """A Sub Admin's /requestadmin flow — a short optional note about
    their traffic source, sent along with the request so the Owner has
    something to verify against before deciding.
    """

    waiting_for_note = State()


class AdminReviewStates(StatesGroup):
    """The Owner's side of resolving a pending Admin request from their
    Telegram DM: tapping "❌ Reject" (see notify_owner_of_admin_request)
    drops the Owner into this state to type the required reason before
    the rejection is actually recorded.
    """

    waiting_for_reject_reason = State()


def build_bot_and_dispatcher(bot_token: str) -> tuple[Bot, Dispatcher]:
    bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    return bot, dp


def _default_bot_commands() -> list[BotCommand]:
    """The command list Telegram shows behind the native "/" menu button
    next to the message input — a second, native way to reach every
    command besides the persistent reply keyboard from
    `_main_menu_keyboard`. Kept in one place so the two never drift apart.
    """
    return [
        BotCommand(command="start", description="বট শুরু করুন / মূল মেনু"),
        BotCommand(command="newlink", description="নতুন শর্ট লিংক তৈরি করুন"),
        BotCommand(command="trafficsource", description="ট্রাফিক সোর্স যোগ/এডিট/মুছুন"),
        BotCommand(command="mybalance", description="ব্যালেন্স ও পেআউট তথ্য দেখুন"),
        BotCommand(command="withdraw", description="টাকা তোলার আবেদন করুন"),
        BotCommand(command="requestadmin", description="Sub Admin থেকে Admin হওয়ার আবেদন করুন"),
        BotCommand(command="panel", description="পূর্ণাঙ্গ ড্যাশবোর্ড খুলুন"),
        BotCommand(command="privacy", description="প্রাইভেসি পলিসি ও শর্তাবলী দেখুন"),
        BotCommand(command="help", description="সাহায্য ও কমান্ড তালিকা"),
    ]


async def set_bot_commands(bot: Bot) -> None:
    """Registers the "/" command menu with Telegram. Safe to call on every
    startup — Telegram just overwrites the previous list, and failure here
    (e.g. no network yet) shouldn't block the rest of startup, so callers
    are expected to wrap this the same way they already wrap set_webhook.
    """
    await bot.set_my_commands(_default_bot_commands())


ROLE_LABELS = {
    Role.OWNER: "ওনার (Owner)",
    Role.ADMIN: "অ্যাডমিন (Admin)",
    Role.SUB_ADMIN: "সাব অ্যাডমিন (Sub Admin)",
    Role.VIEWER: "ভিউয়ার (Viewer)",
}


def _role_label(role: Role) -> str:
    return ROLE_LABELS.get(role, str(role.value))


def _welcome_text(admin) -> str:
    label = _role_label(admin.role)
    if admin.role == Role.VIEWER:
        return (
            "<b>TGSHORTBOT-এ স্বাগতম</b>\n"
            f"<b>বর্তমান রোল:</b> {label}\n\n"
            "লিংক শর্ট করে আয় শুরু করতে প্রথমে একটি <b>Traffic Source</b> (আপনার চ্যানেল, গ্রুপ বা প্রোফাইল) যোগ করুন।\n"
            "• সোর্স যোগ করলেই আপনি স্বয়ংক্রিয়ভাবে <b>সাব অ্যাডমিন</b> হয়ে যাবেন\n"
            "• এরপর থেকেই শর্ট লিংক তৈরি করে প্রতিটি ভিউ থেকে আয় করতে পারবেন\n\n"
            "শুরু করতে নিচের <b>ট্রাফিক সোর্স</b> বাটনে ট্যাপ করুন।"
        )
    return (
        "<b>TGSHORTBOT-এ স্বাগতম</b>\n"
        f"<b>বর্তমান রোল:</b> {label}\n\n"
        "লিংক শর্ট করুন, আপনার চ্যানেল বা গ্রুপে শেয়ার করুন এবং প্রতিটি যাচাইকৃত ভিউ থেকে আয় করুন।\n\n"
        "নিচের মেনু থেকে আপনার প্রয়োজনীয় অপশন বেছে নিন:"
    )


def _gen_short_code(length: int = 7) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choices(alphabet, k=length))


# ---------------------------------------------------------------------------
# Policy gate — every user must Accept the Owner-editable policy text
# (models.PolicySetting) before doing anything else with the bot. New users
# hit this on their very first /start (either entry point below); existing
# users hit it again the moment the Owner edits the text and bumps its
# version (see storage.update_policy_text), via PolicyGateMiddleware.
# ---------------------------------------------------------------------------

POLICY_ACCEPT_PREFIX = "policy:accept:"
POLICY_REJECT_PREFIX = "policy:reject:"
_NO_RESUME = "none"  # sentinel meaning "no deep-linked view to resume after Accept"


def _policy_keyboard(resume_code: str | None) -> InlineKeyboardMarkup:
    token = resume_code or _NO_RESUME
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="গ্রহণ করুন (Accept)", callback_data=f"{POLICY_ACCEPT_PREFIX}{token}"),
                InlineKeyboardButton(text="প্রত্যাখ্যান করুন (Reject)", callback_data=f"{POLICY_REJECT_PREFIX}{token}"),
            ]
        ]
    )


async def _prompt_policy(event: Message | CallbackQuery, policy, resume_code: str | None = None) -> None:
    """Sends the Accept/Reject popup. `resume_code` — the short_code from
    a deep-linked /start — is carried inside the button's own callback_data
    so a first-time viewer who clicked someone's shared link still lands
    on that link's ad-unlock button after tapping Accept, instead of losing
    that context and landing on the generic main menu.
    """
    text = f"<b>নিয়মাবলী ও শর্তাবলী</b>\n\n{policy.text}\n\nচালিয়ে যেতে নিচের বাটনে ট্যাপ করুন:"
    kb = _policy_keyboard(resume_code)
    if isinstance(event, CallbackQuery):
        await event.answer("অনুগ্রহ করে আগে নিয়মাবলী গ্রহণ করুন।", show_alert=True)
        if event.message:
            await event.message.answer(text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb)


class PolicyGateMiddleware(BaseMiddleware):
    """Intercepts every Message/CallbackQuery for an *existing* Admin whose
    `policy_accepted_version` is behind the currently active PolicySetting
    (i.e. the Owner edited the policy after this Admin already accepted an
    older version) and re-prompts instead of running the real handler.

    Brand-new users (no Admin row yet) are deliberately let through here —
    they're gated inside the /start handlers themselves once `_ensure_admin`
    has created their row, since only those handlers know whether a
    deep-linked short_code needs to be preserved through the prompt.

    The Accept/Reject callback itself is always let through (matched by
    its callback_data prefix), or the popup could never be dismissed.
    """

    def __init__(self, storage) -> None:
        self.storage = storage
        super().__init__()

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)

        if isinstance(event, CallbackQuery) and (
            event.data or ""
        ).startswith((POLICY_ACCEPT_PREFIX, POLICY_REJECT_PREFIX)):
            return await handler(event, data)

        admin = await self.storage.get_admin(user.id)
        if admin is None:
            return await handler(event, data)  # /start will create + gate it

        if not await self.storage.has_accepted_current_policy(user.id):
            await _prompt_policy(event, await self.storage.get_policy_setting())
            return None  # swallow — don't run the real handler

        return await handler(event, data)


# Labels for the persistent bottom keyboard — every command is a tap away
# instead of something the user has to remember and type out.
MAIN_MENU_LABELS = {
    "newlink": "নতুন লিংক",
    "trafficsource": "ট্রাফিক সোর্স",
    "mybalance": "ব্যালেন্স",
    "withdraw": "উইথড্র",
    "privacy": "প্রাইভেসি পলিসি",
    "help": "সাহায্য",
}


def _main_menu_keyboard(panel_url: str) -> ReplyKeyboardMarkup:
    """Persistent reply keyboard shown after /start and /help so the
    Admin never has to type a command by hand — every button here maps
    1:1 onto one of the bot's slash commands (see the `menu_*` handlers
    in register_handlers).

    Deliberately has no Dashboard button of its own anymore. A reply-
    keyboard `web_app` button pointing at a URL that's identical (or
    even cache-busted-but-similar) every time has been observed
    occasionally opening a stale outside-Telegram-looking page instead
    of the real Mini App — a real risk with an ad network's moderator
    tapping around the bot (Adsgram Clause 5: "the bot must be working
    at the time of moderation"). The BotFather-configured Menu Button
    and the `/panel` command's own inline button remain as the two ways
    into the dashboard; `panel_url` is kept as a parameter here only so
    every existing call site doesn't need to change.
    """
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=MAIN_MENU_LABELS["newlink"]),
                KeyboardButton(text=MAIN_MENU_LABELS["trafficsource"]),
            ],
            [
                KeyboardButton(text=MAIN_MENU_LABELS["mybalance"]),
                KeyboardButton(text=MAIN_MENU_LABELS["withdraw"]),
            ],
            [
                KeyboardButton(text=MAIN_MENU_LABELS["help"]),
                KeyboardButton(text=MAIN_MENU_LABELS["privacy"]),
            ],
        ],
        resize_keyboard=True,
    )


def _traffic_source_menu(admin) -> tuple[str, InlineKeyboardMarkup]:
    """Builds the "your traffic sources" list message + inline keyboard —
    reused after every add/edit/delete so the Admin always lands back on
    an up-to-date view of everything they've got on file.
    """
    rows: list[list[InlineKeyboardButton]] = []
    if admin.traffic_sources:
        lines = ["<b>আপনার ট্রাফিক সোর্সসমূহ</b>\n"]
        for i, s in enumerate(admin.traffic_sources, start=1):
            lines.append(f"{i}. <b>{s.platform}</b>\n    {s.url}")
            rows.append(
                [
                    InlineKeyboardButton(text=f"এডিট #{i}", callback_data=f"ts_edit:{s.id}"),
                    InlineKeyboardButton(text=f"মুছুন #{i}", callback_data=f"ts_del:{s.id}"),
                ]
            )
        text = "\n".join(lines)
    else:
        text = (
            "<b>ট্রাফিক সোর্স</b>\n\n"
            "এখনো কোনো ট্রাফিক সোর্স যোগ করা হয়নি।\n"
            "লিংক তৈরির আগে অন্তত একটি সোর্স যোগ করুন।"
        )
    rows.append([InlineKeyboardButton(text="+ নতুন সোর্স যোগ করুন", callback_data="ts_add")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_owner_of_withdrawal(bot: Bot, settings, admin, req) -> None:
    """Pings the Owner's Telegram chat the moment a withdrawal is
    requested — whether it came from the bot's own /withdraw flow or from
    the panel's withdrawal form — so the Owner never has to go looking
    for it.
    """
    who = admin.display_name or (f"@{admin.username}" if admin.username else f"id {admin.telegram_id}")
    if admin.traffic_sources:
        ts_line = "\n" + "\n".join(
            f'• {s.platform}: <a href="{s.url}">{s.url}</a>' for s in admin.traffic_sources
        )
    else:
        ts_line = " সেট করা নেই"
    method_label = "bKash" if req.method.value == "bkash" else "Nagad"

    text = (
        "<b>নতুন উইথড্র রিকোয়েস্ট</b>\n\n"
        f"<b>Admin:</b> {who}\n"
        f"<b>পরিমাণ:</b> ৳{req.amount:.2f}\n"
        f"<b>পদ্ধতি:</b> {method_label}\n"
        f"<b>অ্যাকাউন্ট:</b> <code>{req.account_number}</code>\n"
        f"<b>Traffic Source:</b>{ts_line}"
    )
    panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="প্যানেলে রিভিউ করুন", web_app=WebAppInfo(url=panel_url))]]
    )
    try:
        await bot.send_message(settings.OWNER_TELEGRAM_ID, text, reply_markup=kb)
    except Exception:
        logger.exception("failed to notify owner about withdrawal request")


async def notify_admin_of_withdrawal_resolution(bot: Bot, settings, admin, req) -> None:
    """Pings the *requesting* Admin's Telegram chat the moment the Owner
    resolves their withdrawal — Paid or Rejected — so they find out
    immediately instead of having to keep re-opening the panel.
    """
    method_label = "bKash" if req.method.value == "bkash" else "Nagad"
    if req.status == WithdrawStatus.PAID:
        text = (
            "<b>পেমেন্ট সম্পন্ন হয়েছে</b>\n\n"
            f"<b>পরিমাণ:</b> ৳{req.amount:.2f}\n"
            f"<b>পদ্ধতি:</b> {method_label}\n"
            f"<b>অ্যাকাউন্ট:</b> <code>{req.account_number}</code>\n\n"
            f"আপনার {method_label} অ্যাকাউন্টে পেমেন্টটি চেক করুন।"
        )
    else:
        reason_line = f"\n<b>কারণ:</b> {req.reject_reason}" if req.reject_reason else ""
        text = (
            "<b>উইথড্র রিকোয়েস্ট প্রত্যাখ্যাত হয়েছে</b>\n\n"
            f"<b>পরিমাণ:</b> ৳{req.amount:.2f}\n"
            f"<b>পদ্ধতি:</b> {method_label}{reason_line}\n\n"
            "বিস্তারিত জানতে Owner-এর সাথে যোগাযোগ করুন।"
        )
    try:
        await bot.send_message(admin.telegram_id, text)
    except Exception:
        logger.exception("failed to notify admin about withdrawal resolution")


_HANDLE_OR_LINK_RE = re.compile(r"(@\w+|https?://\S+|t\.me/\S+|www\.\S+)", re.IGNORECASE)


def public_profile_name(profile_name: str | None, fallback_name: str | None = None) -> str:
    """The only identity shown in the public payout group: the Admin's
    Telegram *profile name* (first + last name), which every Telegram
    account has. Never the @username and never the numeric ID, so nobody
    can message an Admin straight from the group. Any @handle or link a
    person put inside their own profile name is stripped too."""
    for raw in (profile_name, fallback_name):
        cleaned = _HANDLE_OR_LINK_RE.sub("", raw or "")
        cleaned = " ".join(cleaned.split())[:40]
        if cleaned:
            return cleaned
    return "Admin"


def payout_announcement_text(admin, req, profile_name: str | None = None) -> str:
    """The public "payment sent" post for the payout group.

    PRIVACY: this text must never contain the withdrawal's account number
    (or any part of it), the Admin's @username, or their Telegram ID — the
    group is public and Admins shouldn't get inboxed from it. Only the
    amount, method, time and the Admin's profile name go in; tests assert
    all of this.
    """
    method_label = "bKash" if req.method.value == "bkash" else "Nagad"
    name = _html.escape(public_profile_name(profile_name, getattr(admin, "display_name", None) if admin else None))
    try:
        paid_at = datetime.fromisoformat(req.resolved_at) if req.resolved_at else datetime.now(timezone.utc)
    except ValueError:
        paid_at = datetime.now(timezone.utc)
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=timezone.utc)
    when = paid_at.astimezone(STATS_TZ).strftime("%d %b %Y, %I:%M %p")
    ref = str(req.request_id)[-6:].upper()
    return (
        "<b>পেমেন্ট সম্পন্ন</b>\n\n"
        f"<b>Admin:</b> {name}\n"
        f"<b>পরিমাণ:</b> ৳{req.amount:.2f}\n"
        f"<b>পদ্ধতি:</b> {method_label}\n"
        f"<b>সময়:</b> {when}\n"
        f"<b>রেফারেন্স:</b> <code>#{ref}</code>"
    )


async def notify_payout_group(bot: Bot, settings, admin, req) -> bool | None:
    """Posts the Paid withdrawal to the payout group, if one is configured.

    Returns None when no group is configured, True when posted, False when
    the post failed (e.g. the bot isn't a member/admin of the group). It
    never raises: a failed announcement must not undo or block the payout.
    """
    chat = (getattr(settings, "PAYOUT_GROUP_ID", "") or "").strip()
    if not chat:
        return None
    chat_id = int(chat) if chat.lstrip("-").isdigit() else chat

    # The Admin's current Telegram profile name, fetched live (so nothing
    # new needs storing). If Telegram can't give it, we fall back to the
    # Owner-set nickname, then plain "Admin" — never the @username or ID.
    profile_name = None
    if admin is not None:
        try:
            tg_chat = await bot.get_chat(admin.telegram_id)
            profile_name = " ".join(p for p in (tg_chat.first_name, tg_chat.last_name) if p)
        except Exception:
            logger.warning("could not read the Telegram profile name for a payout announcement")

    try:
        await bot.send_message(chat_id, payout_announcement_text(admin, req, profile_name))
        return True
    except Exception:
        logger.exception("failed to post the payout announcement to the payout group")
        return False


ADMIN_REQUEST_APPROVE_PREFIX = "areq:approve:"
ADMIN_REQUEST_REJECT_PREFIX = "areq:reject:"


async def notify_owner_of_admin_request(bot: Bot, settings, admin, note: str | None, stats: dict | None = None) -> None:
    """Pings the Owner the instant a Sub Admin submits an Admin request
    (bot's /requestadmin flow, or the panel's equivalent button) — with
    enough at-a-glance context (traffic sources, link/view/earning
    totals) to actually judge the PRD's "strong traffic source + works
    regularly" bar, plus one-tap Approve/Reject right from the DM so the
    Owner doesn't have to open the panel just to say yes.
    """
    who = admin.display_name or (f"@{admin.username}" if admin.username else f"id {admin.telegram_id}")
    if admin.traffic_sources:
        ts_line = "\n" + "\n".join(
            f'• {s.platform}: <a href="{s.url}">{s.url}</a>' for s in admin.traffic_sources
        )
    else:
        ts_line = " সেট করা নেই"
    stats_line = ""
    if stats:
        stats_line = (
            f"\n<b>মোট লিংক:</b> {stats.get('total_links', 0)} · "
            f"<b>মোট ভিউ:</b> {stats.get('total_views', 0)} · "
            f"<b>লাইফটাইম আয়:</b> ৳{stats.get('lifetime_income', 0):.2f}"
        )
    note_line = f"\n\n<b>বার্তা:</b> {note}" if note else ""
    text = (
        "<b>নতুন Admin রিকোয়েস্ট</b>\n\n"
        f"<b>সাব অ্যাডমিন:</b> {who} (<code>{admin.telegram_id}</code>)\n"
        f"<b>সদস্য হয়েছেন:</b> {admin.created_at[:10]}\n"
        f"<b>Traffic Source:</b>{ts_line}"
        f"{stats_line}"
        f"{note_line}"
    )
    panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="গ্রহণ করুন", callback_data=f"{ADMIN_REQUEST_APPROVE_PREFIX}{admin.telegram_id}"),
                InlineKeyboardButton(text="প্রত্যাখ্যান করুন", callback_data=f"{ADMIN_REQUEST_REJECT_PREFIX}{admin.telegram_id}"),
            ],
            [InlineKeyboardButton(text="প্যানেলে দেখুন", web_app=WebAppInfo(url=panel_url))],
        ]
    )
    try:
        await bot.send_message(settings.OWNER_TELEGRAM_ID, text, reply_markup=kb)
    except Exception:
        logger.exception("failed to notify owner about admin request")


async def notify_sub_admin_of_admin_request_resolution(bot: Bot, admin, approved: bool, reason: str | None) -> None:
    """Pings the requesting Sub Admin the moment the Owner approves or
    rejects their Admin request."""
    if approved:
        text = (
            "<b>অভিনন্দন — Admin রোল অনুমোদিত হয়েছে</b>\n\n"
            f"আপনি এখন <b>{_role_label(Role.ADMIN)}</b>। আপনার নতুন সুবিধাগুলো এখন থেকেই কার্যকর।"
        )
    else:
        reason_line = f"\n<b>কারণ:</b> {reason}" if reason else ""
        text = (
            "<b>Admin রিকোয়েস্ট প্রত্যাখ্যাত হয়েছে</b>"
            f"{reason_line}\n\n"
            "নিয়মিত কাজ ও শক্তিশালী ট্রাফিক সোর্সসহ পরে আবার /requestadmin দিয়ে আবেদন করতে পারবেন।"
        )
    try:
        await bot.send_message(admin.telegram_id, text)
    except Exception:
        logger.exception("failed to notify sub admin about admin request resolution")


async def notify_sub_admin_of_cpm_change(bot: Bot, admin, cpm: float | None) -> None:
    """Owner-only per-Sub-Admin CPM override changed from the panel."""
    if cpm is None:
        text = (
            "<b>CPM রেট আপডেট</b>\n\n"
            "আপনার আলাদা CPM রেট সরিয়ে ফেলা হয়েছে — এখন থেকে প্ল্যাটফর্মের সাধারণ CPM প্রযোজ্য হবে।"
        )
    else:
        text = (
            "<b>CPM রেট আপডেট</b>\n\n"
            f"Owner আপনার জন্য আলাদা CPM রেট নির্ধারণ করেছেন: <b>৳{cpm * 1000:.2f}</b> / ১,০০০ ভিউ।"
        )
    try:
        await bot.send_message(admin.telegram_id, text)
    except Exception:
        logger.exception("failed to notify sub admin about cpm change")


async def notify_admin_of_ad_count_change(bot: Bot, admin, ad_count: int | None) -> None:
    """Owner-only per-Admin/Sub-Admin ad count override changed from the
    panel. Sent to either role — this override isn't tier-restricted
    like the CPM one is."""
    if ad_count is None:
        text = (
            "<b>বিজ্ঞাপন সংখ্যা আপডেট</b>\n\n"
            "আপনার আলাদা বিজ্ঞাপন সংখ্যা সরিয়ে ফেলা হয়েছে — এখন থেকে প্ল্যাটফর্মের সাধারণ সংখ্যা প্রযোজ্য হবে।"
        )
    else:
        text = (
            "<b>বিজ্ঞাপন সংখ্যা আপডেট</b>\n\n"
            f"Owner আপনার সব লিংকের জন্য বিজ্ঞাপন সংখ্যা নির্ধারণ করেছেন: <b>{ad_count}টি</b>।\n"
            "এটি আপনার নতুন ও আগের সব লিংকে সাথে সাথেই প্রযোজ্য।"
        )
    try:
        await bot.send_message(admin.telegram_id, text)
    except Exception:
        logger.exception("failed to notify admin about ad count change")


async def notify_sub_admin_of_auto_delete_change(bot: Bot, admin, months: int | None) -> None:
    """Owner-only per-Sub-Admin link auto-delete window changed from the
    panel — this is the "ম্যাসেজ" the Owner sends about it, per the
    feature spec: a heads-up DM rather than a silent setting change.
    """
    if months:
        text = (
            "<b>লিংক অটো-ডিলেট আপডেট</b>\n\n"
            f"Owner আপনার নতুন লিংকের জন্য <b>{months} মাস</b> অটো-ডিলেট সময়সীমা নির্ধারণ করেছেন।\n"
            "আগের তৈরি করা লিংকে এটি প্রযোজ্য নয়।"
        )
    else:
        text = (
            "<b>লিংক অটো-ডিলেট আপডেট</b>\n\n"
            "Owner আপনার লিংকের অটো-ডিলেট সময়সীমা বাতিল করেছেন — নতুন লিংকগুলো আর স্বয়ংক্রিয়ভাবে মুছে যাবে না।"
        )
    try:
        await bot.send_message(admin.telegram_id, text)
    except Exception:
        logger.exception("failed to notify sub admin about auto-delete change")


def _bot_short_url_for(code: str, settings) -> str:
    """Mirrors app.py's _short_url_for — kept as a separate copy since
    bot.py builds links directly through storage rather than calling its
    own HTTP API. When settings.MINI_APP_SHORT_NAME is configured (a
    Mini App attached to this bot via @BotFather's /newapp), viewers who
    tap the shared link land straight on the ad-lock page with no chat
    step in between; otherwise this falls back to the original
    t.me/<bot>?start=<code> flow handled by start_with_code below.
    """
    if getattr(settings, "MINI_APP_SHORT_NAME", ""):
        return f"https://t.me/{settings.BOT_USERNAME}/{settings.MINI_APP_SHORT_NAME}?startapp={code}"
    return f"https://t.me/{settings.BOT_USERNAME}?start={code}"


async def _effective_ad_count(
    storage, link_owner_telegram_id: int | None = None, category_id: str | None = None
) -> int:
    """How many ads a viewer actually watches to unlock a given link
    right now — a category-level override on this specific link's own
    category (if any), then the owning Admin/Sub Admin's own
    `Admin.ad_count` profile override if the Owner set one, otherwise
    the platform-wide `AdNetworkSetting.slot_sequence` length — see
    models.effective_ad_count()'s full priority order. Used only for the
    human-readable count in bot messages (the "চালিয়ে যান (Nটি বিজ্ঞাপন
    দেখুন)" button text); the real enforcement lives in
    app.py/webapp/viewer.html — this must stay in sync with that so the
    number a viewer sees before tapping through never disagrees with the
    actual ad-lock page they land on. `link_owner_telegram_id=None`
    (e.g. no link context yet) always falls back to the platform
    default; `category_id=None` (a link with no category, or the caller
    genuinely has no link context) skips the category-level check.
    """
    ans = await storage.get_ad_network_setting()
    owner = await storage.get_admin(link_owner_telegram_id) if link_owner_telegram_id else None
    category = storage._category_for_id(link_owner_telegram_id, category_id) if link_owner_telegram_id else None
    return effective_ad_count(owner, ans, category)


def register_handlers(dp: Dispatcher, storage, settings) -> None:
    # Runs before every other handler below — see PolicyGateMiddleware's
    # own docstring for exactly what it does and doesn't intercept.
    policy_gate = PolicyGateMiddleware(storage)
    dp.message.middleware(policy_gate)
    dp.callback_query.middleware(policy_gate)

    async def _ensure_admin(telegram_id: int, username: str | None):
        return await storage.get_or_create_admin(telegram_id, username, settings.OWNER_TELEGRAM_ID)

    async def _create_link_and_reply(message: Message, admin, url: str) -> None:
        code = _gen_short_code()
        while storage.code_exists(code):
            code = _gen_short_code()
        link = await storage.create_link(code, admin.telegram_id, url)
        short_url = _bot_short_url_for(code, settings)
        ad_count = await _effective_ad_count(storage, admin.telegram_id)
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await message.answer(
            "<b>শর্ট লিংক তৈরি হয়েছে</b>\n\n"
            f"<code>{short_url}</code>\n\n"
            f"• আপনার Traffic Source-এ লিংকটি শেয়ার করুন\n"
            f"• ভিউয়াররা {ad_count}টি বিজ্ঞাপন দেখার পর গন্তব্য পেজে পৌঁছাবেন",
            reply_markup=_main_menu_keyboard(panel_url),
        )

    # ------------------------------------------------------------------
    # Persistent main-menu buttons — registered first (before any FSM
    # state handler further down) so a tap always wins, even mid-flow
    # (e.g. partway through /withdraw), instead of being swallowed as
    # free text by that state's own handler. Each one clears whatever
    # state was active and then delegates to the matching slash-command
    # handler, so the two stay in lockstep by construction.
    # ------------------------------------------------------------------

    @dp.message(F.text == MAIN_MENU_LABELS["newlink"])
    async def menu_newlink(message: Message, state: FSMContext) -> None:
        await state.clear()
        await newlink_cmd(message, SimpleNamespace(args=None), state)

    @dp.message(F.text == MAIN_MENU_LABELS["trafficsource"])
    async def menu_trafficsource(message: Message, state: FSMContext) -> None:
        await trafficsource_cmd(message, state)

    @dp.message(F.text == MAIN_MENU_LABELS["mybalance"])
    async def menu_mybalance(message: Message, state: FSMContext) -> None:
        await state.clear()
        await mybalance_cmd(message)

    @dp.message(F.text == MAIN_MENU_LABELS["withdraw"])
    async def menu_withdraw(message: Message, state: FSMContext) -> None:
        await state.clear()
        await withdraw_cmd(message, state)

    @dp.message(F.text == MAIN_MENU_LABELS["help"])
    async def menu_help(message: Message, state: FSMContext) -> None:
        await state.clear()
        await help_cmd(message)

    @dp.message(F.text == MAIN_MENU_LABELS["privacy"])
    async def menu_privacy(message: Message, state: FSMContext) -> None:
        await state.clear()
        await privacy_cmd(message)

    # ------------------------------------------------------------------
    # /start
    # ------------------------------------------------------------------

    @dp.message(CommandStart(deep_link=True))
    async def start_with_code(message: Message, command) -> None:
        code = command.args
        await _ensure_admin(message.from_user.id, message.from_user.username)
        if not await storage.has_accepted_current_policy(message.from_user.id):
            await _prompt_policy(message, await storage.get_policy_setting(), resume_code=code)
            return
        link = await storage.get_link(code) if code else None
        if not link:
            await message.answer("এই শর্ট লিংকটি খুঁজে পাওয়া যায়নি বা মেয়াদোত্তীর্ণ।")
            return
        ad_count = await _effective_ad_count(storage, link.owner_telegram_id, link.category_id)
        view_url = f"{settings.WEBAPP_BASE_URL}/r/{code}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(
                    text=f"লিংক খুলুন ({ad_count}টি বিজ্ঞাপন)", web_app=WebAppInfo(url=view_url)
                )]
            ]
        )
        await message.answer(
            "<b>স্পনসর-সমর্থিত লিংক</b>\n\n"
            f"গন্তব্যে পৌঁছাতে নিচের বাটনে ট্যাপ করুন। মাত্র {ad_count}টি সংক্ষিপ্ত বিজ্ঞাপন দেখা শেষ হলেই লিংকটি স্বয়ংক্রিয়ভাবে খুলে যাবে।",
            reply_markup=kb,
        )

    @dp.message(CommandStart())
    async def start_plain(message: Message) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        if not await storage.has_accepted_current_policy(message.from_user.id):
            await _prompt_policy(message, await storage.get_policy_setting())
            return
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await message.answer(
            _welcome_text(admin),
            reply_markup=_main_menu_keyboard(panel_url),
        )

    @dp.callback_query(F.data.startswith(POLICY_ACCEPT_PREFIX))
    async def policy_accept_cb(callback: CallbackQuery) -> None:
        admin = await _ensure_admin(callback.from_user.id, callback.from_user.username)
        admin = await storage.accept_policy(callback.from_user.id) or admin
        await callback.answer("ধন্যবাদ! ✅")
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass

        resume_code = callback.data[len(POLICY_ACCEPT_PREFIX):]
        if resume_code and resume_code != _NO_RESUME:
            link = await storage.get_link(resume_code)
            if link:
                ad_count = await _effective_ad_count(storage, link.owner_telegram_id, link.category_id)
                view_url = f"{settings.WEBAPP_BASE_URL}/r/{resume_code}"
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(
                            text=f"লিংক খুলুন ({ad_count}টি বিজ্ঞাপন)",
                            web_app=WebAppInfo(url=view_url),
                        )]
                    ]
                )
                await callback.message.answer(
                    "<b>স্পনসর-সমর্থিত লিংক</b>\n\n"
                    f"গন্তব্যে পৌঁছাতে নিচের বাটনে ট্যাপ করুন। মাত্র {ad_count}টি সংক্ষিপ্ত বিজ্ঞাপন দেখা শেষ হলেই লিংকটি স্বয়ংক্রিয়ভাবে খুলে যাবে।",
                    reply_markup=kb,
                )
                return

        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await callback.message.answer(
            _welcome_text(admin),
            reply_markup=_main_menu_keyboard(panel_url),
        )

    @dp.callback_query(F.data.startswith(POLICY_REJECT_PREFIX))
    async def policy_reject_cb(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.message.answer(
                "আপনি শর্তাবলী গ্রহণ করেননি, তাই বটটি এখন ব্যবহার করা যাচ্ছে না।\n"
                "মত পরিবর্তন করলে /start লিখে আবার চেষ্টা করুন।"
            )

    # ------------------------------------------------------------------
    # /trafficsource
    # ------------------------------------------------------------------

    @dp.message(Command("trafficsource"))
    async def trafficsource_cmd(message: Message, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        await state.clear()
        text, kb = _traffic_source_menu(admin)
        await message.answer(text, reply_markup=kb)

    @dp.callback_query(F.data == "ts_menu")
    async def trafficsource_menu_cb(callback: CallbackQuery, state: FSMContext) -> None:
        admin = await _ensure_admin(callback.from_user.id, callback.from_user.username)
        await state.clear()
        text, kb = _traffic_source_menu(admin)
        if callback.message:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    # -- add a new source --------------------------------------------

    @dp.callback_query(F.data == "ts_add")
    async def trafficsource_add_start(callback: CallbackQuery, state: FSMContext) -> None:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=f"ts_newplat:{key}")]
                for key, label in TRAFFIC_PLATFORMS
            ]
            + [[InlineKeyboardButton(text="ফিরে যান", callback_data="ts_menu")]]
        )
        await state.set_state(TrafficSourceStates.waiting_for_new_platform)
        if callback.message:
            await callback.message.edit_text("নতুন সোর্সের প্ল্যাটফর্মটি বেছে নিন:", reply_markup=kb)
        await callback.answer()

    @dp.callback_query(TrafficSourceStates.waiting_for_new_platform, F.data.startswith("ts_newplat:"))
    async def trafficsource_new_platform_chosen(callback: CallbackQuery, state: FSMContext) -> None:
        platform_key = (callback.data or "").split(":", 1)[1]
        label = dict(TRAFFIC_PLATFORMS).get(platform_key, "Other")
        await state.update_data(platform=label)
        await state.set_state(TrafficSourceStates.waiting_for_new_url)
        if callback.message:
            await callback.message.edit_text(
                f"প্ল্যাটফর্ম: <b>{label}</b>\n\n"
                f"এখন আপনার {label} চ্যানেল/গ্রুপ/প্রোফাইলের লিংকটি পাঠান (যেখানে আপনি শর্ট লিংক শেয়ার করবেন):"
            )
        await callback.answer()

    @dp.message(TrafficSourceStates.waiting_for_new_url)
    async def trafficsource_new_url_received(message: Message, state: FSMContext) -> None:
        url = (message.text or "").strip()
        if not url.startswith(("http://", "https://")):
            await message.answer("সঠিক লিংক দিন (http:// বা https:// দিয়ে শুরু হতে হবে)।")
            return
        data = await state.get_data()
        platform = data.get("platform", "Other")
        was_viewer = (await _ensure_admin(message.from_user.id, message.from_user.username)).role == Role.VIEWER
        await storage.add_traffic_source(message.from_user.id, platform, url)
        await state.clear()
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        text, kb = _traffic_source_menu(admin)
        promo_line = (
            f"\n\n🎉 অভিনন্দন! আপনি এখন <b>{_role_label(Role.SUB_ADMIN)}</b> — এখন থেকে লিংক তৈরি করে আয় করতে পারবেন।"
            if was_viewer and admin.role == Role.SUB_ADMIN
            else ""
        )
        await message.answer(
            f"✅ নতুন ট্রাফিক সোর্স যোগ হয়েছে:\n<b>{platform}</b> — {url}\n\nএখন আপনি /newlink দিয়ে লিংক শর্ট করতে পারবেন।"
            + promo_line + "\n\n" + text,
            reply_markup=kb,
        )

    # -- edit an existing source --------------------------------------

    @dp.callback_query(F.data.startswith("ts_edit:"))
    async def trafficsource_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
        source_id = (callback.data or "").split(":", 1)[1]
        await state.update_data(edit_source_id=source_id)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=f"ts_editplat:{key}")]
                for key, label in TRAFFIC_PLATFORMS
            ]
            + [[InlineKeyboardButton(text="ফিরে যান", callback_data="ts_menu")]]
        )
        await state.set_state(TrafficSourceStates.waiting_for_edit_platform)
        if callback.message:
            await callback.message.edit_text(
                "নতুন প্ল্যাটফর্মটি বেছে নিন (আগেরটাই রাখতে চাইলে সেটিই আবার বেছে নিন):", reply_markup=kb
            )
        await callback.answer()

    @dp.callback_query(TrafficSourceStates.waiting_for_edit_platform, F.data.startswith("ts_editplat:"))
    async def trafficsource_edit_platform_chosen(callback: CallbackQuery, state: FSMContext) -> None:
        platform_key = (callback.data or "").split(":", 1)[1]
        label = dict(TRAFFIC_PLATFORMS).get(platform_key, "Other")
        await state.update_data(platform=label)
        await state.set_state(TrafficSourceStates.waiting_for_edit_url)
        if callback.message:
            await callback.message.edit_text(f"প্ল্যাটফর্ম: <b>{label}</b>\n\nনতুন লিংকটি পাঠান:")
        await callback.answer()

    @dp.message(TrafficSourceStates.waiting_for_edit_url)
    async def trafficsource_edit_url_received(message: Message, state: FSMContext) -> None:
        url = (message.text or "").strip()
        if not url.startswith(("http://", "https://")):
            await message.answer("সঠিক লিংক দিন (http:// বা https:// দিয়ে শুরু হতে হবে)।")
            return
        data = await state.get_data()
        source_id = data.get("edit_source_id")
        platform = data.get("platform")
        updated = await storage.update_traffic_source(
            message.from_user.id, source_id, platform=platform, url=url
        )
        await state.clear()
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        text, kb = _traffic_source_menu(admin)
        if updated:
            await message.answer(
                f"✅ সোর্সটি আপডেট হয়েছে:\n<b>{updated.platform}</b> — {updated.url}\n\n" + text, reply_markup=kb
            )
        else:
            await message.answer("সোর্সটি খুঁজে পাওয়া যায়নি — হয়তো ইতিমধ্যে মুছে ফেলা হয়েছে।\n\n" + text, reply_markup=kb)

    # -- delete a source ------------------------------------------------

    @dp.callback_query(F.data.startswith("ts_del:"))
    async def trafficsource_delete(callback: CallbackQuery, state: FSMContext) -> None:
        source_id = (callback.data or "").split(":", 1)[1]
        await storage.delete_traffic_source(callback.from_user.id, source_id)
        await state.clear()
        admin = await _ensure_admin(callback.from_user.id, callback.from_user.username)
        text, kb = _traffic_source_menu(admin)
        if callback.message:
            await callback.message.edit_text("🗑 সোর্সটি মুছে ফেলা হয়েছে।\n\n" + text, reply_markup=kb)
        await callback.answer()

    # ------------------------------------------------------------------
    # /newlink
    # ------------------------------------------------------------------

    @dp.message(Command("newlink"))
    async def newlink_cmd(message: Message, command, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        if not admin.traffic_sources:
            await message.answer(
                "লিংক শর্ট করার আগে আপনার অন্তত একটি <b>Traffic Source</b> যোগ করতে হবে — অর্থাৎ আপনি কোথা থেকে "
                "ভিউয়ার আনবেন (টেলিগ্রাম চ্যানেল, ইউটিউব চ্যানেল ইত্যাদির লিংক)।\n\n"
                "/trafficsource কমান্ড দিয়ে এখনই যোগ করুন।"
            )
            return
        url = command.args.strip() if command.args else None
        if url:
            if not url.startswith(("http://", "https://")):
                await message.answer(
                    "সঠিক লিংক দিন, http:// অথবা https:// দিয়ে শুরু হতে হবে।\nউদাহরণ: /newlink https://example.com"
                )
                return
            await _create_link_and_reply(message, admin, url)
            return
        await state.set_state(NewLinkStates.waiting_for_url)
        await message.answer("যে লিংকটি শর্ট করতে চান সেটি পাঠান (http:// বা https:// দিয়ে শুরু হতে হবে):")

    @dp.message(NewLinkStates.waiting_for_url)
    async def newlink_receive_url(message: Message, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        url = (message.text or "").strip()
        if not url.startswith(("http://", "https://")):
            await message.answer("সঠিক লিংক দিন, যেমন https://example.com দিয়ে শুরু হতে হবে।")
            return
        await state.clear()
        await _create_link_and_reply(message, admin, url)

    # ------------------------------------------------------------------
    # /mybalance
    # ------------------------------------------------------------------

    @dp.message(Command("mybalance"))
    async def mybalance_cmd(message: Message) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        cpm_setting = await storage.get_cpm_setting()
        my_cpm = admin.sub_admin_cpm if (admin.role == Role.SUB_ADMIN and admin.sub_admin_cpm is not None) else None
        lines = [
            "<b>আপনার ব্যালেন্স ও পেআউট তথ্য</b>\n",
            f"<b>রোল:</b> {_role_label(admin.role)}",
            f"<b>নিশ্চিত ব্যালেন্স:</b> ৳{admin.balance_confirmed:.2f}",
        ]

        if cpm_setting.mode == CPMMode.SCHEDULED:
            started = datetime.fromisoformat(cpm_setting.cycle_started_at)
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            deadline = started + timedelta(hours=cpm_setting.cycle_duration_hours)
            remaining = max(0, int((deadline - datetime.now(timezone.utc)).total_seconds()))
            h, rem = divmod(remaining, 3600)
            m, _ = divmod(rem, 60)

            my_codes = {l.short_code for l in storage.links.values() if l.owner_telegram_id == admin.telegram_id}
            pending_views = len(
                [v for v in storage.views.values() if v.short_code in my_codes and v.counted_status == CountedStatus.PENDING_PAYOUT]
            )
            lines.append(f"<b>পরবর্তী পেআউট:</b> {h}ঘ {m}মি পরে")
            lines.append(f"<b>পেন্ডিং ভিউ:</b> {pending_views}")
            if my_cpm is not None:
                lines.append(f"\n<b>আপনার নির্ধারিত CPM:</b> ৳{my_cpm * 1000:.2f} / ১,০০০ ভিউ (পেআউটে প্রযোজ্য)।")
            else:
                lines.append("\nনোট: পেমেন্টের চূড়ান্ত রেট পেআউটের মুহূর্তে নির্ধারিত হয়।")
        else:
            effective = my_cpm if my_cpm is not None else cpm_setting.current_cpm
            lines.append(
                f"<b>বর্তমান CPM (Real-time):</b> ৳{effective * 1000:.2f} / ১,০০০ ভিউ"
                + (" (আপনার আলাদা রেট)" if my_cpm is not None else "")
            )

        if admin.role == Role.SUB_ADMIN:
            if admin.admin_request_status == AdminRequestStatus.PENDING:
                lines.append("\n<b>Admin আবেদন:</b> পর্যালোচনাধীন")
            elif admin.admin_request_status == AdminRequestStatus.REJECTED:
                lines.append(
                    f"\n<b>Admin আবেদন:</b> প্রত্যাখ্যাত ({admin.admin_request_reason or '—'})\n"
                    "আবার আবেদন করতে /requestadmin লিখুন।"
                )
            else:
                lines.append("\nযোগ্যতা অর্জন করলে /requestadmin দিয়ে Admin হওয়ার আবেদন করতে পারেন।")

        await message.answer("\n".join(lines))

    # ------------------------------------------------------------------
    # /withdraw
    # ------------------------------------------------------------------

    @dp.message(Command("withdraw"))
    async def withdraw_cmd(message: Message, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        cpm_setting = await storage.get_cpm_setting()
        if cpm_setting.withdrawals_paused:
            await message.answer(
                "<b>উইথড্র সাময়িকভাবে বন্ধ</b>\n\n"
                + (cpm_setting.withdrawals_paused_message or "Owner এখন উইথড্র সিস্টেম সাময়িকভাবে বন্ধ রেখেছেন। একটু পরে আবার চেষ্টা করুন।")
            )
            return
        if admin.balance_confirmed <= 0:
            await message.answer("তোলার মতো কোনো নিশ্চিত ব্যালেন্স নেই।")
            return
        if admin.balance_confirmed < cpm_setting.min_withdraw_amount:
            await message.answer(
                "<b>সর্বনিম্ন উইথড্র সীমা পূর্ণ হয়নি</b>\n\n"
                f"<b>সর্বনিম্ন পরিমাণ:</b> ৳{cpm_setting.min_withdraw_amount:.2f}\n"
                f"<b>আপনার নিশ্চিত ব্যালেন্স:</b> ৳{admin.balance_confirmed:.2f}"
            )
            return
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="bKash"), KeyboardButton(text="Nagad")]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await state.set_state(WithdrawStates.waiting_for_method)
        min_line = (
            f"\n<b>সর্বনিম্ন উইথড্র:</b> ৳{cpm_setting.min_withdraw_amount:.2f}"
            if cpm_setting.min_withdraw_amount > 0
            else ""
        )
        await message.answer(
            "<b>উইথড্র আবেদন</b>\n\n"
            f"<b>নিশ্চিত ব্যালেন্স:</b> ৳{admin.balance_confirmed:.2f}{min_line}\n\n"
            "পেমেন্ট পদ্ধতি বেছে নিন:",
            reply_markup=kb,
        )

    @dp.message(WithdrawStates.waiting_for_method, F.text.in_({"bKash", "Nagad"}))
    async def withdraw_method(message: Message, state: FSMContext) -> None:
        await state.update_data(method="bkash" if message.text == "bKash" else "nagad")
        await state.set_state(WithdrawStates.waiting_for_account)
        await message.answer(
            "১১ ডিজিটের বিকাশ/নগদ নম্বরটি পাঠান (যেমন: 017XXXXXXXX):", reply_markup=ReplyKeyboardRemove()
        )

    @dp.message(WithdrawStates.waiting_for_method)
    async def withdraw_method_invalid(message: Message) -> None:
        await message.answer("অনুগ্রহ করে নিচের বাটন থেকে bKash অথবা Nagad বেছে নিন।")

    @dp.message(WithdrawStates.waiting_for_account)
    async def withdraw_account(message: Message, state: FSMContext) -> None:
        account_raw = (message.text or "").strip()
        error = bd_mobile_validation_error(account_raw)
        if error:
            await message.answer(f"❌ {error}\n\nআবার সঠিক নম্বরটি পাঠান, যেমন: 017XXXXXXXX")
            return
        await state.update_data(account_number=normalize_bd_mobile_number(account_raw))
        await state.set_state(WithdrawStates.waiting_for_amount)
        await message.answer("কত টাকা তুলতে চান? (শুধু সংখ্যা লিখুন)")

    @dp.message(WithdrawStates.waiting_for_amount)
    async def withdraw_amount(message: Message, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        cpm_setting = await storage.get_cpm_setting()
        if cpm_setting.withdrawals_paused:
            await state.clear()
            await message.answer(
                "⏸ " + (cpm_setting.withdrawals_paused_message or "Owner এখন উইথড্র সিস্টেম সাময়িকভাবে বন্ধ রেখেছেন। একটু পরে আবার চেষ্টা করুন।")
            )
            return
        try:
            amount = float((message.text or "").strip())
        except ValueError:
            await message.answer("সঠিক সংখ্যা লিখুন, যেমন 250 অথবা 250.50")
            return
        if amount <= 0 or amount > admin.balance_confirmed:
            await message.answer(
                f"পরিমাণ অবশ্যই ০ থেকে বড় এবং নিশ্চিত ব্যালেন্সের ({admin.balance_confirmed:.2f}) মধ্যে হতে হবে।"
            )
            return
        if amount < cpm_setting.min_withdraw_amount:
            await message.answer(
                f"সর্বনিম্ন উইথড্র পরিমাণ <b>{cpm_setting.min_withdraw_amount:.2f}</b>। এর কম অ্যামাউন্টে আবেদন করা যাবে না।\n"
                "সঠিক পরিমাণ লিখুন:"
            )
            return
        data = await state.get_data()
        try:
            req = await storage.create_withdrawal(
                admin.telegram_id, amount, WithdrawMethod(data["method"]), data["account_number"]
            )
        except InsufficientBalanceError as e:
            await message.answer(
                f"আপনার আগের pending আবেদনগুলো বাদ দিয়ে উইথড্র করার মতো ব্যালেন্স আছে <b>{e.available:.2f}</b>। "
                "এর মধ্যে একটি পরিমাণ লিখুন:"
            )
            return
        await state.clear()
        await notify_owner_of_withdrawal(message.bot, settings, admin, req)
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await message.answer(
            "<b>উইথড্র আবেদন গৃহীত হয়েছে</b>\n\n"
            f"<b>রেফারেন্স ID:</b> <code>{req.request_id[:8]}</code>\n"
            f"<b>পরিমাণ:</b> ৳{amount:.2f}\n\n"
            "Owner-কে জানানো হয়েছে — যাচাই শেষে আপনার অ্যাকাউন্টে টাকা পাঠানো হবে।",
            reply_markup=_main_menu_keyboard(panel_url),
        )

    # ------------------------------------------------------------------
    # /requestadmin — Sub Admin asks to be promoted to Admin
    # ------------------------------------------------------------------

    @dp.message(Command("requestadmin"))
    async def requestadmin_cmd(message: Message, state: FSMContext) -> None:
        admin = await _ensure_admin(message.from_user.id, message.from_user.username)
        if admin.role != Role.SUB_ADMIN:
            if admin.role == Role.ADMIN:
                await message.answer("আপনি ইতিমধ্যে একজন Admin। 🛡️")
            elif admin.role == Role.OWNER:
                await message.answer("আপনি Owner — আপনার এই কমান্ডের দরকার নেই।")
            else:
                await message.answer(
                    "Admin হওয়ার আবেদন করার আগে আপনাকে প্রথমে Sub Admin হতে হবে — "
                    "/trafficsource দিয়ে অন্তত একটি Traffic Source যোগ করুন।"
                )
            return
        if admin.admin_request_status == AdminRequestStatus.PENDING:
            await message.answer("আপনার Admin রিকোয়েস্টটি এখনো Owner-এর কাছে পর্যালোচনাধীন। ফলাফলের জন্য অপেক্ষা করুন।")
            return
        await state.set_state(AdminRequestStates.waiting_for_note)
        await message.answer(
            "🆙 <b>Admin হওয়ার আবেদন</b>\n\n"
            "আপনার ট্রাফিক সোর্স কতটা শক্তিশালী এবং আপনি কতটা নিয়মিত কাজ করছেন তা সংক্ষেপে লিখুন "
            "(Owner এটি যাচাই করে সিদ্ধান্ত নেবেন)। বার্তা ছাড়া পাঠাতে চাইলে <code>skip</code> লিখুন।"
        )

    @dp.message(AdminRequestStates.waiting_for_note)
    async def requestadmin_note_received(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        note = None if raw.lower() == "skip" else raw
        await state.clear()
        admin = await storage.submit_admin_request(message.from_user.id, note)
        if not admin:
            await message.answer("দুঃখিত, কিছু একটা ভুল হয়েছে — আবার /requestadmin দিয়ে চেষ্টা করুন।")
            return
        stats = await storage.admin_stats(message.from_user.id)
        await notify_owner_of_admin_request(message.bot, settings, admin, note, stats)
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await message.answer(
            "✅ আপনার Admin রিকোয়েস্ট Owner-এর কাছে পাঠানো হয়েছে। ফলাফল জানানো হবে।",
            reply_markup=_main_menu_keyboard(panel_url),
        )

    @dp.callback_query(F.data.startswith(ADMIN_REQUEST_APPROVE_PREFIX))
    async def admin_request_approve_cb(callback: CallbackQuery) -> None:
        if callback.from_user.id != settings.OWNER_TELEGRAM_ID:
            await callback.answer("শুধুমাত্র Owner এই সিদ্ধান্ত নিতে পারবেন।", show_alert=True)
            return
        telegram_id = int((callback.data or "").rsplit(":", 1)[1])
        admin = await storage.resolve_admin_request(telegram_id, approve=True, reason=None, resolved_by=callback.from_user.id)
        if not admin:
            await callback.answer("এই রিকোয়েস্টটি আর পেন্ডিং নেই (হয়তো আগেই সমাধান করা হয়েছে)।", show_alert=True)
            return
        await notify_sub_admin_of_admin_request_resolution(callback.bot, admin, approved=True, reason=None)
        await callback.answer("Admin হিসেবে গৃহীত হয়েছে ✅")
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
                who = admin.display_name or (f"@{admin.username}" if admin.username else f"id {admin.telegram_id}")
                await callback.message.answer(f"✅ {who} এখন Admin।")
            except Exception:
                pass

    @dp.callback_query(F.data.startswith(ADMIN_REQUEST_REJECT_PREFIX))
    async def admin_request_reject_cb(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.from_user.id != settings.OWNER_TELEGRAM_ID:
            await callback.answer("শুধুমাত্র Owner এই সিদ্ধান্ত নিতে পারবেন।", show_alert=True)
            return
        telegram_id = int((callback.data or "").rsplit(":", 1)[1])
        target = await storage.get_admin(telegram_id)
        if not target or target.admin_request_status != AdminRequestStatus.PENDING:
            await callback.answer("এই রিকোয়েস্টটি আর পেন্ডিং নেই (হয়তো আগেই সমাধান করা হয়েছে)।", show_alert=True)
            return
        await state.set_state(AdminReviewStates.waiting_for_reject_reason)
        await state.update_data(reject_telegram_id=telegram_id)
        await callback.answer()
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.message.answer("প্রত্যাখ্যানের কারণ লিখে পাঠান (এটি সাব অ্যাডমিনকে জানানো হবে):")

    @dp.message(AdminReviewStates.waiting_for_reject_reason)
    async def admin_request_reject_reason_received(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        telegram_id = data.get("reject_telegram_id")
        reason = (message.text or "").strip()
        await state.clear()
        if not telegram_id or not reason:
            await message.answer("কারণ পাওয়া যায়নি — কিছু ভুল হয়েছে, প্যানেল থেকে চেষ্টা করুন।")
            return
        admin = await storage.resolve_admin_request(
            int(telegram_id), approve=False, reason=reason, resolved_by=message.from_user.id
        )
        if not admin:
            await message.answer("এই রিকোয়েস্টটি আর পেন্ডিং নেই।")
            return
        await notify_sub_admin_of_admin_request_resolution(message.bot, admin, approved=False, reason=reason)
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        who = admin.display_name or (f"@{admin.username}" if admin.username else f"id {admin.telegram_id}")
        await message.answer(f"❌ {who}-এর Admin রিকোয়েস্ট প্রত্যাখ্যান করা হয়েছে এবং তাকে জানানো হয়েছে।", reply_markup=_main_menu_keyboard(panel_url))

    # ------------------------------------------------------------------
    # /panel, /help
    # ------------------------------------------------------------------

    @dp.message(Command("panel"))
    async def panel_cmd(message: Message) -> None:
        await _ensure_admin(message.from_user.id, message.from_user.username)
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel?_t={int(datetime.now(timezone.utc).timestamp())}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="ড্যাশবোর্ড খুলুন", web_app=WebAppInfo(url=panel_url))]]
        )
        await message.answer(
            "<b>TGSHORTBOT ড্যাশবোর্ড</b>\n\nআপনার আয়, শর্ট লিংক, অ্যানালিটিক্স ও সেটিংস দেখতে নিচের বাটনে ট্যাপ করুন:",
            reply_markup=kb,
        )

    @dp.message(Command("help"))
    async def help_cmd(message: Message) -> None:
        panel_url = f"{settings.WEBAPP_BASE_URL}/panel"
        await message.answer(
            "<b>কমান্ড ও মেনু গাইড</b>\n\n"
            "• <b>নতুন লিংক</b> (/newlink) — নতুন শর্ট লিংক তৈরি করুন\n"
            "• <b>ট্রাফিক সোর্স</b> (/trafficsource) — সোর্স যোগ, এডিট বা মুছুন\n"
            "• <b>ব্যালেন্স</b> (/mybalance) — নিশ্চিত ব্যালেন্স ও পেআউট তথ্য\n"
            "• <b>উইথড্র</b> (/withdraw) — bKash/Nagad-এ টাকা তোলার আবেদন\n"
            "• <b>প্রাইভেসি পলিসি</b> (/privacy) — নিয়মাবলী ও শর্তাবলী\n"
            "• <b>Admin আবেদন</b> (/requestadmin) — Sub Admin থেকে Admin রিকোয়েস্ট\n\n"
            "পূর্ণাঙ্গ ড্যাশবোর্ড খুলতে /panel লিখুন অথবা নিচের মেনু বাটন ব্যবহার করুন।",
            reply_markup=_main_menu_keyboard(panel_url),
        )

    @dp.message(Command("privacy"))
    async def privacy_cmd(message: Message) -> None:
        policy = await storage.get_policy_setting()
        privacy_url = f"{settings.WEBAPP_BASE_URL}/privacy"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="ব্রাউজারে পড়ুন", url=privacy_url)]]
        )
        await message.answer(
            f"<b>প্রাইভেসি পলিসি ও শর্তাবলী</b>\n\n{policy.text}",
            reply_markup=kb,
        )
