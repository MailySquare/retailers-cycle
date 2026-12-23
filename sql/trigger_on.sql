BEGIN;
DROP TRIGGER IF EXISTS trg_retailers_no_cycle ON retailer_project.retailers;
CREATE TRIGGER trg_retailers_no_cycle
AFTER INSERT OR UPDATE OF id, parent_id ON retailer_project.retailers
FOR EACH ROW EXECUTE FUNCTION retailer_project.trg_retailers_no_cycle_fn();
COMMIT;
