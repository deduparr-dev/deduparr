"""
Email notification service for scan events
"""

from html import escape

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.notifications.helpers import detail_lines, send_notification
from app.services.scan.runner import ScanTotals


async def send_scan_complete_email(db: AsyncSession, totals: ScanTotals) -> None:
    """Mail what a scheduled scan did, and what it could not read"""
    libraries = ", ".join(f'"{escape(lib)}"' for lib in totals.libraries_scanned)
    state, outcome, skipped = "Complete", "has completed successfully", ""
    if totals.skipped:
        state, outcome = "Incomplete", "could not read everything"
        skipped = "<p><strong>Skipped:</strong></p>" + detail_lines(totals.skipped)

    await send_notification(
        db,
        subject=f"Deduparr - Scan {state}",
        title=f"Duplicate Scan {state}",
        content=f"""
        <p>Your scheduled duplicate scan {outcome}.</p>
        {skipped}
        <div style="background-color: #2a2a2a; padding: 15px; border-radius: 8px; margin: 15px 0;">
            <p style="margin: 5px 0;"><strong>Libraries Scanned:</strong> {libraries or "None"}</p>
            <p style="margin: 5px 0;"><strong>Duplicate Files Found:</strong> {totals.duplicates_found}</p>
            <p style="margin: 5px 0;"><strong>New Duplicate Sets:</strong> {totals.sets_created}</p>
            <p style="margin: 5px 0;"><strong>Updated Sets:</strong> {totals.sets_updated}</p>
            <p style="margin: 5px 0;"><strong>Removed Sets:</strong> {totals.sets_removed}</p>
        </div>
        
        <p>You can review and manage these duplicates in your Deduparr dashboard.</p>
        """,
    )
