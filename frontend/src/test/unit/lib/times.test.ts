import { describe, it, expect } from "vitest";
import { formatDuration } from "@/lib/utils/times";

describe("formatDuration", () => {
  it.each([
    ["2026-12-30T10:00:00Z", "0s"],
    ["2026-12-30T10:00:45Z", "45s"],
    ["2026-12-30T10:00:59.999Z", "59s"],
    ["2026-12-30T10:01:00Z", "1m 0s"],
    ["2026-12-30T10:01:12Z", "1m 12s"],
    ["2026-12-30T11:00:00Z", "1h 0m 0s"],
    ["2026-12-30T11:04:02Z", "1h 4m 2s"],
    ["2026-12-31T11:00:05Z", "25h 0m 5s"],
  ])("from ten o'clock to %s is %s", (completedAt, duration) => {
    expect(formatDuration("2026-12-30T10:00:00Z", completedAt)).toBe(duration);
  });

  it("is never negative", () => {
    expect(formatDuration("2026-12-30T10:00:05Z", "2026-12-30T10:00:00Z")).toBe(
      "0s",
    );
  });
});
