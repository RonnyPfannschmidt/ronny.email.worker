// Wide enough for the queue beside the bundle it opens, which is then still in view.
const WIDE = "(min-width: 80rem)";

export const screen = $state({ wide: false });

const query = matchMedia(WIDE);
screen.wide = query.matches;
query.addEventListener("change", (event) => (screen.wide = event.matches));
