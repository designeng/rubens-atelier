// How the options of a request look to a person. The option names are the API's: the MCP server and
// custom workflows use them, so only the label changes here.
const LABELS: Record<string, string> = { merged: "I've merged it", answered: "Send answer" };
export const optionLabel = (option: string): string => LABELS[option] ?? option.charAt(0).toUpperCase() + option.slice(1);

// The next agent run would have nothing new to go on; the server refuses these without a comment too.
export const needsText = (option: string): boolean => option === "answered" || option === "rework";

// The first answer is the suggested one, except "merged": it only records what was done on GitHub.
export function optionClass(option: string, index: number): "danger" | "primary" | "" {
  if (/abandon|cancel|reject|give up/i.test(option)) return "danger";
  return index === 0 && option !== "merged" ? "primary" : "";
}

/** What the comment box asks for, given what the options do with it. */
export function commentPrompt(options: string[]): string {
  if (options.includes("answered")) return "Your answer";
  if (options.includes("rework")) return "What to change (needed for Rework)";
  return "Comment for the next agent (optional)";
}

/** Why the option can't be sent yet; empty when it can. */
export function missingText(option: string, comment: string): string {
  if (!needsText(option) || comment.trim()) return "";
  return option === "answered" ? "Write your answer first." : "Write what to change first.";
}
