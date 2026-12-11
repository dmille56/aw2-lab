export const BOARD_ANIMATION_KEY = "aw2-client-board-animation";

function storageOrNull(storage?: Storage): Storage | null {
  try {
    return storage ?? window.localStorage;
  } catch {
    return null;
  }
}

// Animation defaults to on; board rendering still stops for the OS-level
// prefers-reduced-motion setting regardless of this preference.
export function readBoardAnimation(storage?: Storage): boolean {
  try {
    return storageOrNull(storage)?.getItem(BOARD_ANIMATION_KEY) !== "off";
  } catch {
    return true;
  }
}

export function saveBoardAnimation(enabled: boolean, storage?: Storage): void {
  try {
    storageOrNull(storage)?.setItem(
      BOARD_ANIMATION_KEY,
      enabled ? "on" : "off",
    );
  } catch {
    // Keep the setting for this visit if browser storage is unavailable.
  }
}
