"""ROM-independent validation of native computer seat selection."""

import asyncio

import pytest

from aw2_lab.cold_boot import ColdBootError, boot_fixed_versus_match


def test_boot_rejects_all_computer_seats(tmp_path) -> None:
    with pytest.raises(ColdBootError, match="at least one externally controlled seat"):
        asyncio.run(
            boot_fixed_versus_match(object(), rom_path=tmp_path / "rom.gba", computer_slots=(1, 2))
        )


def test_boot_rejects_unknown_or_duplicate_computer_seats(tmp_path) -> None:
    for slots in ((3,), (1, 1), (0,)):
        with pytest.raises(ColdBootError, match="unique configured player slots"):
            asyncio.run(
                boot_fixed_versus_match(
                    object(), rom_path=tmp_path / "rom.gba", computer_slots=slots
                )
            )
