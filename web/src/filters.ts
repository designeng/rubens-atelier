import type { Board, ItemOut } from "./api/types";
import { attentionBadge } from "./format";

/** What the board is narrowed to; "" in a field means any. */
export interface Filter {
  text: string; // part of a title, or an issue number
  reason: string; // the label of a card that needs you
  who: string; // an employee's id, or AGENTS
  urgency: string; // a priority value
}
export const AGENTS = "agents";
export const NO_FILTER: Filter = { text: "", reason: "", who: "", urgency: "" };

export const isFiltering = (f: Filter): boolean => Object.values(f).some((v) => v.trim() !== "");

export function matches(item: ItemOut, f: Filter): boolean {
  const text = f.text.trim().toLowerCase();
  if (text && !item.title.toLowerCase().includes(text) && `#${item.issue}` !== text && String(item.issue) !== text) return false;
  if (f.reason && (!item.attention || attentionBadge(item.attention).label !== f.reason)) return false;
  if (f.who && (f.who === AGENTS ? !!item.employee_id : item.employee_id !== f.who)) return false;
  return !f.urgency || item.priority === Number(f.urgency);
}

export function filterBoard(board: Board, f: Filter): Board {
  if (!isFiltering(f)) return board;
  return Object.fromEntries(Object.entries(board).map(([col, items]) => [col, (items as ItemOut[]).filter((i) => matches(i, f))])) as unknown as Board;
}

/** The reasons there is something to filter by, in the order of the cards. */
export const reasons = (board: Board): string[] => [
  ...new Set(board.needs_human.flatMap((i) => (i.attention ? [attentionBadge(i.attention).label] : []))),
];
