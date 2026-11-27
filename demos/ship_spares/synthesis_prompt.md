# Synthesis Prompt: Ship-Spares Procurement (Synthetic Demo Corpus)

Generate a synthetic marine ship-spares procurement corpus clearly labeled `[SYNTHETIC DEMO DOCUMENT]`:

1. `spares_catalogue.csv` (>= 60 rows, 65 parts):
   - Columns: `part_no`, `description`, `category`, `stock`, `unit`, `unit_price_usd`, `warehouse_location`, `preferred_supplier`.
   - Categories: Main Engine, Auxiliary Pumps, Valves & Piping, Electrical & Sensors, Safety & Deck.

2. `supplier_a_nordic_marine.pdf` (2 pages, narrative bullet/memo style):
   - Page 1: Nordic Marine Supply — Pricing & Discounts (5% discount on orders >= $5,000; 8% on >= $15,000), Minimum Order Quantity (MOQ 2 units for gaskets/seals, 1 unit for valves/pumps), Lead Times (7 calendar days for mechanical/valves, 14 calendar days for electrical).
   - Page 2: Incoterms & Warranty (FOB Rotterdam, Net-30 payment terms, 12-month OEM warranty, 20% restocking fee on non-defective returns).

3. `supplier_b_pacific_spares.pdf` (2 pages, intentionally different structured spec-sheet/table style):
   - Page 1: Pacific Spares Pte Ltd — Rate Card & Freight (Minimum order value $500; Standard sea freight 10 calendar days included CIF Singapore; Express air freight 4 calendar days with 12% surcharge on part subtotal).
   - Page 2: Commercial Terms & Expediting (Net-45 payment terms, 18-month warranty on pumps/valves, 3% early-payment discount if settled within 10 days, weekend port delivery fee $180 flat).

4. `procurement_guidelines.pdf` (2 pages):
   - Page 1: Approval Thresholds (Buyer sign-off up to $2,500; Fleet Manager $2,500.01–$10,000; Technical Director above $10,000) and Competitive Bidding (3 written quotes required above $5,000 unless sole-source OEM).
   - Page 2: Safety-Critical & Emergency Rules (Class-critical propulsion/steering parts must be OEM-certified; Vessel-Off-Hire emergency orders allow Fleet Manager verbal override with 48-hour post-facto PO).
