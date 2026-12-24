import { nextTick, ref } from "vue";
import { ApiError } from "./api/client";

/** A form's errors: `fields` go beside the inputs named in `inputs` (API field name to element id),
 *  `err` is everything else, shown by the buttons. */
export function useFormErrors(inputs: Record<string, string> = {}) {
  const err = ref("");
  const fields = ref<Record<string, string>>({});

  function reset(): void {
    err.value = "";
    fields.value = {};
  }
  function show(found: Record<string, string>): void {
    const near = Object.entries(found).filter(([name]) => Object.hasOwn(inputs, name));
    fields.value = Object.fromEntries(near);
    err.value = Object.entries(found)
      .filter(([name]) => !Object.hasOwn(inputs, name))
      .map(([, text]) => text)
      .join(" ");
    if (near.length) void nextTick(() => document.getElementById(inputs[near[0][0]])?.focus());
  }
  function fail(e: unknown): void {
    if (e instanceof ApiError && Object.keys(e.fields).length) show(e.fields);
    else {
      fields.value = {};
      err.value = e instanceof Error ? e.message : String(e);
    }
  }
  return { err, fields, reset, show, fail };
}
