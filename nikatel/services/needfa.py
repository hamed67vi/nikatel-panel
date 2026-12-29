"""The short Persian lines of the things that need the owner (1.69.429).

The owner, 2026-12-29, a picture of the alerts chat full of "Far standby: … is cut … its users are carried on …" and "… are on their own tunnel again": "these messages are not clear at all, there are far too many
of them … I want only what is needed to be sent to me - not that the way of something was changed, but what I must act on, like changing an IP, or a server that goes off … in short messages, in Persian, like
«the server went off»". In three days the panel had sent about 760 messages; 713 of them told of something it had already looked after by itself.

So a message of a job has two forms: the whole English text (the Log keeps it, always) and - only when the thing needs HIM - one short Persian line, built here. `telegram.notice()` sends the line while the
switch «Only what needs me» of the Telegram box is on (the default), and nothing when there is no line. Every function here is pure; a name is written as it is (Latin letters, digits).
"""
from __future__ import annotations

NEED_KINDS = ("server", "panel", "node", "config")          # the things whose DOWN / UP is told while the switch is on. A tunnel is not one of them: the Doctor repairs or moves it, and a config that stays cut behind it is told
KIND = {"server": "سرور", "panel": "پنل", "node": "نود", "config": "کانفیگ", "tunnel": "تونل"}
DOWN = {"server": ("خاموش شد", "خاموش شدند"), "panel": ("جواب نمی‌دهد", "جواب نمی‌دهند"), "node": ("قطع شد", "قطع شدند"), "config": ("قطع شد", "قطع شدند"), "tunnel": ("قطع شد", "قطع شدند")}
UP = {"server": ("روشن شد", "روشن شدند"), "panel": ("برگشت", "برگشتند"), "node": ("وصل شد", "وصل شدند"), "config": ("وصل شد", "وصل شدند"), "tunnel": ("وصل شد", "وصل شدند")}
STILL = {"server": "خاموش است", "panel": "جواب نمی‌دهد", "node": "قطع است", "config": "قطع است", "tunnel": "قطع است"}
NAMES_SHOWN = 6


def dur(seconds) -> str:
    """How long, in a few Persian words: «45 ثانیه», «12 دقیقه», «2 ساعت و 10 دقیقه», «3 روز و 4 ساعت»."""
    s = max(0, int(seconds or 0))

    if s < 60:
        return f"{s} ثانیه"

    if s < 3600:
        return f"{s // 60} دقیقه"

    if s < 86400:
        return f"{s // 3600} ساعت" + (f" و {s % 3600 // 60} دقیقه" if s % 3600 >= 60 else "")

    return f"{s // 86400} روز" + (f" و {s % 86400 // 3600} ساعت" if s % 86400 >= 3600 else "")


def _thing(kind: str, name: str) -> str:
    """«سرور x», «نود n از پنل p» (the name of a node is "panel/node")."""
    if kind == "node" and "/" in name:
        panel, node = name.split("/", 1)
        return f"نود {node} از پنل {panel}"

    return f"{KIND.get(kind, kind)} {name}"


def _many(names: list[str]) -> str:
    return "، ".join(names[:NAMES_SHOWN]) + (f" و {len(names) - NAMES_SHOWN} مورد دیگر" if len(names) > NAMES_SHOWN else "")


def _lines(mark: str, words: dict, by_kind: dict, group_min, again: str = "") -> str:
    out: list[str] = []

    for kind, items in by_kind.items():
        names = [str(x[0]) for x in items]

        if len(names) >= max(2, int(group_min(kind))):          # (many of a kind at the same moment have one cause: one line, like the English "N servers fail together")
            out.append(f"{mark} {len(names)} {KIND.get(kind, kind)} با هم {again}{words[kind][1]}: {_many(names)}")
            continue

        out += [f"{mark} {_thing(kind, n)} {again}{words[kind][0]}" for n in names]

    return "\n".join(out)


def down(by_kind: dict, group_min) -> str:
    """The lines of a DOWN message. `by_kind`: kind -> [(name, …)], as alerts.run() collects them; `group_min(kind)`: how many of a kind make one line."""
    return _lines("🔴", DOWN, by_kind, group_min)


def up(by_kind: dict, group_min) -> str:
    return _lines("🟢", UP, by_kind, group_min)


def still(items: list[tuple[str, str, int]]) -> str:
    """The reminders: (kind, name, seconds it has been bad)."""
    return "\n".join(f"⚠️ {_thing(k, n)} هنوز {STILL.get(k, 'قطع است')} ({dur(s)})" for k, n, s in items)


def flapping(items: list[tuple[str, str, int]]) -> str:
    """A thing that keeps going down and up: (kind, name, outages in the last hour)."""
    return "\n".join(f"🟠 {_thing(k, n)} مدام قطع و وصل می‌شود ({c} بار در یک ساعت)" for k, n, c in items)


def change_ip(name: str) -> str:
    return f"⚠️ آی‌پی سرور {name} از ایران بسته است. تعویض آی‌پی لازم است."


def ip_fine(name: str) -> str:
    return f"🟢 آی‌پی سرور {name} دوباره از ایران باز است."


def server_full(name: str, cpu) -> str:
    return f"⚠️ سرور {name} پر شده است" + (f" (CPU {cpu} درصد)." if cpu not in (None, "", "?") else ".")


def l2tp(is_down: bool, seconds: int = 0) -> str:
    return f"🔴 L2TP قطع است ({dur(seconds)})." if is_down else "🟢 L2TP دوباره وصل شد."


def outbound(name: str, old: str, new: str) -> str:
    """The exits of an outbound: told when none answers, and when they answer again after that. Fewer exits than all ("degraded") needs nothing: the load goes through the rest."""
    if new == "down":
        return f"🔴 خروجی {name} قطع است."

    return f"🟢 خروجی {name} دوباره وصل شد." if new == "ok" and old == "down" else ""


def relay(name: str, active: bool) -> str:
    return f"🟢 رله خروجی روی {name} دوباره کار می‌کند." if active else f"🔴 رله خروجی روی {name} کار نمی‌کند."


def no_room(name: str, tunnels: int) -> str:
    return f"⚠️ سرور ایران {name} خاموش است و برای {tunnels} تونل آن جایی نیست."


def after_move(server: str, down_configs: int) -> str:
    return f"⚠️ بعد از جابه‌جایی تونل‌های {server} هنوز {down_configs} کانفیگ قطع است."


def move_trouble(server: str) -> str:
    return f"⚠️ جابه‌جایی خودکار تونل‌های {server} کامل نشد."


def pg_night(needs: int) -> str:
    return f"⚠️ بروزرسانی شبانه PasarGuard: {needs} مورد کار شما را لازم دارد."
