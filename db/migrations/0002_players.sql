-- 0002: the Players module (stage 3).
-- Segments, campaigns and VIP levels are computed by the functions in
-- db/functions/players.sql. This migration adds the two tables they fill,
-- indexes for their lookups and the rights n8n needs to run them.

-- The VIP manager's work list: players who reached the top VIP level and
-- whales at risk. last_contact and notes are typed by the VIP manager in the
-- "VIP players" tab; the Night workflow copies them here.
CREATE TABLE vip_players (
    player_id    bigint      PRIMARY KEY REFERENCES players (id),
    manager      text        NOT NULL,
    assigned_at  timestamptz NOT NULL,
    last_contact date,
    notes        text        NOT NULL DEFAULT '',
    reminded_at  timestamptz  -- the one "no contact yet" reminder went out
);

-- One row per campaign and week (Monday to Sunday, studio time), written once
-- the week can be judged: 7 days after its last message, with game data for
-- all those days. The rows only keep counts; the shares come from them.
CREATE TABLE campaign_results (
    campaign        text        NOT NULL,
    week_start      date        NOT NULL,  -- the Monday
    goal            text        NOT NULL CHECK (goal IN ('came_back', 'bought')),
    sent            integer     NOT NULL CHECK (sent >= 0),     -- pushes sent
    control         integer     NOT NULL CHECK (control >= 0),  -- recorded, not sent
    sent_reached    integer     NOT NULL CHECK (sent_reached BETWEEN 0 AND sent),
    control_reached integer     NOT NULL CHECK (control_reached BETWEEN 0 AND control),
    evaluated_at    timestamptz NOT NULL,
    PRIMARY KEY (campaign, week_start)
);

-- Lookups of the nightly recalculation, the campaigns and the VIP list.
CREATE INDEX player_segments_date_idx ON player_segments (segment_date);
CREATE INDEX player_messages_player_idx ON player_messages (player_id, created_at);
CREATE INDEX player_messages_created_idx ON player_messages (created_at);
CREATE INDEX vip_history_player_idx ON vip_history (player_id, changed_at);

-- n8n (role n8n_app) runs the module's functions, and a function works with the
-- rights of whoever calls it. The recalculation replaces a day of segments;
-- messages and level changes are only added; the VIP list takes the manager's
-- edits; a level is the only thing n8n changes about a player.
GRANT INSERT, DELETE ON player_segments TO n8n_app;
GRANT INSERT ON player_messages, vip_history, campaign_results TO n8n_app;
GRANT INSERT, UPDATE ON vip_players TO n8n_app;
GRANT UPDATE (vip_level) ON players TO n8n_app;
