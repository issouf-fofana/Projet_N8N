-- Corrige mv_factures_joined : comparait pfth_total (HT, Cyrus) à
-- valorisation_ttc (TTC, Asten), générant un faux "écart de valorisation"
-- systématique dès qu'il y a de la TVA, alors que la facture est bien
-- intégrée. Utilise désormais valorisation_ht (comparaison HT/HT cohérente).
--
-- Découvert le 2026-12-09 : cle_facture=1700281050 avait ecart_valo=122652
-- en comparant HT (681328) à TTC (803980), alors que valorisation_ht
-- (681328) matchait exactement pfth_total (681328, écart = 0).
--
-- La colonne reste nommée "valo_ttc" pour ne pas casser le code Python et
-- les templates qui la lisent déjà — seule sa source change (HT au lieu de
-- TTC).

DROP MATERIALIZED VIEW IF EXISTS mv_factures_joined CASCADE;

CREATE MATERIALIZED VIEW mv_factures_joined AS
SELECT c.cle_facture,
    c.nfac,
    c.nsee,
    c.dfac_str,
    c.dfac_date,
    c.cidc,
    sum(c.pfth) AS pfth_total,
    count(DISTINCT c.lart) AS nb_articles,
    COALESCE(max(a.quantite_totale), 0::numeric) AS qt_asten,
    max(a.valorisation_ht) AS valo_ttc,
    CASE
        WHEN max(a.n_bon_livraison::text) IS NOT NULL THEN true
        ELSE false
    END AS integree,
    max(es.statut::text) AS statut_manuel,
    CASE
        WHEN max(a.n_bon_livraison::text) IS NOT NULL AND COALESCE(max(a.quantite_totale), 0::numeric) > 0::numeric THEN 'integre'::text
        WHEN max(a.n_bon_livraison::text) IS NOT NULL THEN 'integre_vide'::text
        WHEN max(es.statut::text) = 'integre'::text THEN 'integre'::text
        WHEN max(es.statut::text) = 'ignore'::text THEN 'ignore'::text
        ELSE 'non_integre'::text
    END AS statut_effectif,
    CASE
        WHEN max(a.n_bon_livraison::text) IS NOT NULL AND max(a.valorisation_ht) IS NOT NULL AND COALESCE(max(a.quantite_totale), 0::numeric) > 0::numeric THEN abs(round(COALESCE(max(a.valorisation_ht), 0::numeric) - sum(c.pfth), 2))
        ELSE 0::numeric
    END AS ecart_valo,
    CASE
        WHEN max(a.n_bon_livraison::text) IS NOT NULL AND max(a.valorisation_ht) IS NOT NULL AND COALESCE(max(a.quantite_totale), 0::numeric) > 0::numeric AND abs(round(COALESCE(max(a.valorisation_ht), 0::numeric) - sum(c.pfth), 2)) > 1::numeric THEN true
        ELSE false
    END AS has_ecart_valo
FROM imports_facturecyrusligne c
LEFT JOIN imports_factureastenligne a ON a.n_bon_livraison::text = c.cle_facture::text AND a.magasin::text = c.cidc::text
LEFT JOIN imports_factureecartstatut es ON es.cle_facture::text = c.cle_facture::text AND es.dfac_str::text = c.dfac_str::text AND es.cidc::text = c.cidc::text
WHERE c.nsee::text <> '19'::text AND c.qlvu >= 0::numeric
GROUP BY c.cle_facture, c.nfac, c.nsee, c.dfac_str, c.dfac_date, c.cidc;

CREATE INDEX idx_mv_fj_cidc ON public.mv_factures_joined USING btree (cidc);
CREATE INDEX idx_mv_fj_integree ON public.mv_factures_joined USING btree (integree);
CREATE INDEX idx_mv_fj_qt ON public.mv_factures_joined USING btree (qt_asten);
CREATE INDEX idx_mv_fj_date ON public.mv_factures_joined USING btree (dfac_date);
CREATE INDEX idx_mv_fj_statut_eff ON public.mv_factures_joined USING btree (statut_effectif);
CREATE INDEX idx_mv_fj_has_ecart_valo ON public.mv_factures_joined USING btree (has_ecart_valo);
CREATE INDEX idx_mv_fj_cidc_date ON public.mv_factures_joined USING btree (cidc, dfac_date);
CREATE INDEX idx_mv_fj_nsee ON public.mv_factures_joined USING btree (nsee);
CREATE INDEX idx_mv_fj_cle ON public.mv_factures_joined USING btree (cle_facture);
