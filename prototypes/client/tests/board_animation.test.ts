import { afterEach, describe, expect, it } from "vitest";
import {
  BOARD_ANIMATION_KEY,
  readBoardAnimation,
  saveBoardAnimation,
} from "../web/board_animation";

afterEach(() => {
  localStorage.clear();
});

describe("board animation preference", () => {
  it("defaults to enabled and restores a saved choice", () => {
    expect(readBoardAnimation()).toBe(true);
    saveBoardAnimation(false);
    expect(readBoardAnimation()).toBe(false);
    saveBoardAnimation(true);
    expect(readBoardAnimation()).toBe(true);
  });

  it("treats only an explicit off value as disabled", () => {
    localStorage.setItem(BOARD_ANIMATION_KEY, "off");
    expect(readBoardAnimation()).toBe(false);
    localStorage.setItem(BOARD_ANIMATION_KEY, "on");
    expect(readBoardAnimation()).toBe(true);
    localStorage.setItem(BOARD_ANIMATION_KEY, "anything-else");
    expect(readBoardAnimation()).toBe(true);
  });

  it("keeps the enabled default when storage is unavailable", () => {
    const blocked = {
      getItem: () => {
        throw new Error("storage blocked");
      },
      setItem: () => {
        throw new Error("storage blocked");
      },
    } as unknown as Storage;
    expect(readBoardAnimation(blocked)).toBe(true);
    expect(() => saveBoardAnimation(false, blocked)).not.toThrow();
    expect(readBoardAnimation(blocked)).toBe(true);
  });
});
