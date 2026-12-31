-- 0131_autopay_subscriptions.sql
-- Recurring autopay / subscription-cycle metadata.
-- All paid plans (Pro/Lab monthly and yearly) are billed via Razorpay
-- Subscriptions; these columns let the app, webhooks and admin panel track
-- mandate status, cycle dates and renewal state consistently.

ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS razorpay_plan_id VARCHAR(128) DEFAULT '';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS billing_cycle VARCHAR(16) DEFAULT 'monthly';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS next_charge_at TIMESTAMPTZ;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS autopay_status VARCHAR(32) DEFAULT 'inactive';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS price_minor INTEGER DEFAULT 0;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS currency VARCHAR(8) DEFAULT 'USD';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS last_payment_id VARCHAR(128) DEFAULT '';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS promo_code VARCHAR(64) DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_subscriptions_razorpay_sub_id
    ON subscriptions(razorpay_subscription_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_autopay_status
    ON subscriptions(autopay_status);
CREATE INDEX IF NOT EXISTS idx_subscriptions_next_charge
    ON subscriptions(next_charge_at);
