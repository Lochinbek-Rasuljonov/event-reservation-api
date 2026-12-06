import asyncio
import os

from celery import Celery
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from database import make_engine
from models import Reservation, Seat, SeatStatus, utcnow

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

celery_app = Celery("tasks", broker=REDIS_URL, backend=REDIS_URL)
celery_app.conf.timezone = "UTC"
celery_app.conf.beat_schedule = {
    "release-expired-holds-every-minute": {
        "task": "tasks.release_expired_reservations",
        "schedule": 60.0,
    },
}


async def release_expired_reservations(session: AsyncSession) -> int:
    """Delete holds whose time ran out and make their seats available again."""
    expired = (Reservation.status == SeatStatus.RESERVED, Reservation.expires_at < utcnow())
    # Seats are locked before reservations, as in the API, so the two can't deadlock.
    # Seats a request is already working on are left for the next run.
    seats = (
        await session.scalars(
            select(Seat)
            .join(Reservation, Reservation.seat_id == Seat.id)
            .where(*expired)
            .with_for_update(of=Seat, skip_locked=True)
        )
    ).all()
    # Checked again now that the seats are locked: a hold may have been replaced in between
    released = (
        await session.scalars(
            delete(Reservation)
            .where(Reservation.seat_id.in_([seat.id for seat in seats]), *expired)
            .returning(Reservation.seat_id)
        )
    ).all()
    await session.execute(update(Seat).where(Seat.id.in_(released)).values(status=SeatStatus.AVAILABLE))
    await session.commit()
    return len(released)


async def _run_release() -> int:
    # Each task call runs in a fresh event loop, so it gets its own engine without a pool
    engine = make_engine(poolclass=NullPool)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            return await release_expired_reservations(session)
    finally:
        await engine.dispose()


@celery_app.task(name="tasks.release_expired_reservations")
def release_expired_reservations_task() -> str:
    return f"Released {asyncio.run(_run_release())} expired holds"
