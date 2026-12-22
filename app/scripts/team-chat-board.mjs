// Run the board's drag and navigation logic on live daemon responses in the local r2 journey.
import { createJiti } from "jiti";

const { moveCard, buildersOf, builderRoute } = await createJiti(import.meta.url).import("../src/screens/Library/libraryStages.ts");
const { order, conv, work, doc } = JSON.parse(process.argv[2]);
if (order) {
  const id = order.columns.approved[1];
  const drop = (to) => moveCard(order, id, "approved", to, 0);
  console.log(JSON.stringify([drop("drafting"), drop("approved")]));
} else {
  const builder = buildersOf([{ conv, work }]).get(doc);
  console.log(JSON.stringify([builder, builder && builderRoute(builder)]));
}
