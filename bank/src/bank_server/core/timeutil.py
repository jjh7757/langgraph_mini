from datetime import date, datetime, time, timedelta, timezone

# 한국은 서머타임이 없어 고정 +9 로 충분하다(Windows 에는 tz 데이터베이스가 없어 ZoneInfo 를 피함).
KST = timezone(timedelta(hours=9), name="KST")


def kst_day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=KST)


def kst_today() -> date:
    return datetime.now(KST).date()
