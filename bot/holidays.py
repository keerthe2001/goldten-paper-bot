"""MCX trading holidays (official calendar), used to set what the bot EXPECTS on a day.

Real prices always decide: if the exchange trades on a day listed here, the bot still trades. The list
only stops the bot from treating a quiet day as a fault (no polling, no "no prices" alerts), and ends
the day at 17:00 when the evening session is closed.

  "full"     both sessions closed
  "morning"  09:00-17:00 closed, evening session open
  "evening"  morning open, evening session closed (New Year's Day)

Update once a year from the MCX circular "Trading Holidays for the calendar year ..." (mid-December).
2027 entries marked (check) differ between published lists: the price check covers them.
"""
import datetime as dt

D = dt.date
MCX_HOLIDAYS: dict[dt.date, str] = {
    # 2026 (MCX circular MCX/TRD/636/2025)
    D(2026, 11, 24): "morning",   # Guru Nanak Jayanti
    D(2026, 12, 25): "full",      # Christmas
    # 2027 (published lists, January 2027 circular to confirm)
    D(2027, 1, 1): "evening",     # New Year's Day: evening closed
    D(2027, 1, 26): "full",       # Republic Day
    D(2027, 3, 10): "morning",    # Id-ul-Fitr (check)
    D(2027, 3, 22): "morning",    # Holi (check: some lists 23 Mar)
    D(2027, 3, 26): "full",       # Good Friday
    D(2027, 4, 14): "morning",    # Ambedkar Jayanti (check)
    D(2027, 4, 15): "morning",    # Ram Navami
    D(2027, 4, 19): "morning",    # Mahavir Jayanti
    D(2027, 5, 17): "morning",    # Bakri Id
    D(2027, 6, 15): "morning",    # Muharram (check: some lists 16 Jun)
    D(2027, 6, 16): "morning",    # Muharram (check)
    D(2027, 10, 29): "full",      # Diwali Laxmi Pujan (Muhurat session announced separately)
}


def expected(day: dt.date) -> str | None:
    """'full', 'morning', 'evening' or None for a normal day (weekends are handled separately)."""
    return MCX_HOLIDAYS.get(day)
