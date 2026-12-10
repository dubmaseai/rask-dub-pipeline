"""Built-in instruction sent to Rask with every chunk project.

It is the same optional `prompt` the web editor has: it guides translation and
the voice style. Kept in one place so the CLI, the workflow and the docs agree.
"""

DEFAULT_PROMPT = (
    "ترجمه و دوبله به فارسی روان، گفتاری و صمیمی باشد؛ هرگز از لحن رسمی، "
    "کتابی یا ادبی استفاده نکن. همه‌ی اعداد، تاریخ‌ها، ساعت‌ها و مبالغ را "
    "همیشه با حروف بنویس (مثلاً «سه» به جای «3») تا طبیعی خوانده شوند. "
    "جمله‌ها کوتاه، طبیعی و قابل بیان در گفتار باشند و از ترجمه‌ی تحت‌اللفظی "
    "پرهیز کن. نام‌های خاص و اصطلاحات فنی را در صورت نیاز به شکل اصلی نگه دار."
)


def resolve_prompt(text: str, no_prompt: bool = False) -> str | None:
    """Pick the instruction for a project.

    An explicit `text` always wins. Otherwise the built-in default is used,
    unless `no_prompt` asks for Rask's own behaviour (no instruction).
    """
    text = (text or "").strip()
    if text:
        return text
    return None if no_prompt else DEFAULT_PROMPT
