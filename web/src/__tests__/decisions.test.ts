import { describe, expect, it } from "vitest";
import { commentPrompt, missingText, optionClass, optionLabel } from "../decisions";

const PR = ["merged", "update", "rework", "abandon"];

describe("options of a request", () => {
  it("say what they do", () => {
    expect(PR.map(optionLabel)).toEqual(["I've merged it", "Update", "Rework", "Abandon"]);
    expect(optionLabel("answered")).toBe("Send answer");
  });

  it("suggest the first one, but never recording a merge", () => {
    expect(PR.map(optionClass)).toEqual(["", "", "", "danger"]);
    expect(["accept", "rework", "abandon"].map(optionClass)).toEqual(["primary", "", "danger"]);
  });

  it("need text when the next run would have nothing new", () => {
    expect(missingText("answered", " \n")).toBeTruthy();
    expect(missingText("rework", "")).toBeTruthy();
    expect(missingText("rework", "Shorter")).toBe("");
    expect(["merged", "accept", "retry", "abandon"].map((o) => missingText(o, ""))).toEqual(["", "", "", ""]);
  });

  it("tell in the box what the text is for", () => {
    expect(commentPrompt(["answered", "abandon"])).toBe("Your answer");
    expect(commentPrompt(PR)).toContain("Rework");
    expect(commentPrompt(["retry", "abandon"])).toContain("optional");
  });
});
