/* The website's doc reader (npm run build:web -> dist-web/): mounts the reader full-window on the
   page's [data-brindle-reader] node, for the doc and org its data attributes name (mount.ts). */

import { createRoot } from "react-dom/client";
import { MOUNT, readMount } from "./mount";
import { WebReader } from "./WebReader";
import "./web.css";

const node = document.querySelector<HTMLElement>(MOUNT);
if (node) createRoot(node).render(<WebReader {...readMount(node)} />);
