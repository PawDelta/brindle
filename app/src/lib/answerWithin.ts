const ANSWER_LIMIT_MS = 30_000;

/* A read that later refreshes wait for has to end: one with no answer by the limit fails, and its late
   answer is dropped. */
export function answerWithin<T>(read: Promise<T>, limitMs = ANSWER_LIMIT_MS): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const limit = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("brindle took too long to answer.")), limitMs);
  });
  return Promise.race([read, limit]).finally(() => clearTimeout(timer));
}
