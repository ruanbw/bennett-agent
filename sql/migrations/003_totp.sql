-- 003: user 表加 TOTP 两步验证两列（可选、默认关）。
-- 目标形状与 sql/init.sql 中 "user" 建表的同名列逐字一致（新库不重放本文件，存量库靠它补齐）。
-- totp_secret 存 EncryptedText 密文（TEXT，与模型列类型一致），可空；totp_enabled 默认 false，
-- 存量行补齐后即 (NULL, false) = 未启用，登录行为不变。全部语句幂等，重复执行是 no-op。
-- 注意：不要改本文件已发布的形状了，日后修正结构靠再加一份新迁移。

ALTER TABLE "user" ADD COLUMN IF NOT EXISTS totp_secret TEXT;
ALTER TABLE "user" ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN NOT NULL DEFAULT false;
