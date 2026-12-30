"""Casamento nome → P.A. (`_lookup_pa_from_index`) e sugestão por semelhança.

Sem Streamlit e sem banco: carrega só as funções puras do app_turso.py pelo ast.
Rodar: python -m unittest discover -s tests
"""
import ast
import re
import unicodedata
import unittest
from difflib import get_close_matches
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app_turso.py"
NOMES = {
    "_RE_PA_SIZE", "_RE_PA_GENERICAS", "_pacc", "_pnorm", "_pstrip", "_pcore",
    "_build_pa_lookup", "_lookup_pa_from_index", "_sugerir_pa_por_semelhanca",
}


def _carregar() -> dict:
    ns = {"re": re, "unicodedata": unicodedata, "_gcm": get_close_matches}
    for no in ast.parse(APP.read_text(encoding="utf-8")).body:
        nome = getattr(no, "name", None)
        if isinstance(no, ast.Assign) and isinstance(no.targets[0], ast.Name):
            nome = no.targets[0].id
        if nome in NOMES:
            exec(compile(ast.Module([no], []), str(APP), "exec"), ns)
    assert NOMES <= set(ns), NOMES - set(ns)
    return ns


NS = _carregar()

# (produto, P.A. certo, de quem herdava por semelhança, P.A. errado)
PARECIDOS = [
    ("INSETICIDA MAGNUM 5KG", "Acefato", "INSETICIDA MAXSAN 5L", "Dinotefuram + Piriproxifem"),
    ("INSETICIDA PERITO 970 SG 10KG", "Acefato", "INSETICIDA SPERTO 10KG", "Acetamiprido + Bifentrina"),
    ("INSETICIDA ZEUS 10L", "Dinotefuram + Lambda-cialotrina", "INSETICIDA TERMINUS 10L", "Acetamiprido + Lambda-cialotrina"),
    ("INSETICIDA TAURA 200 EC 5L", "Piriproxifem", "INSETICIDA BAZUKA 216 SL 20L", "Metomil"),
]


class PrincipioAtivo(unittest.TestCase):
    def setUp(self):
        self.idx = NS["_build_pa_lookup"]({
            "DECTOMAX INJETAVEL FRASCO 500ML": "Doramectina",
            "ROUNDUP ORIGINAL MAIS": "Glifosato",
            "INSEMAX POUR ON 1L": "Cipermetrina + Clorpirifós",
        })

    def pa(self, nome, idx=None):
        return NS["_lookup_pa_from_index"](nome, *(idx or self.idx))

    def sug(self, nome, idx=None):
        return NS["_sugerir_pa_por_semelhanca"](nome, idx or self.idx)

    def test_etapas_firmes_continuam(self):
        self.assertEqual(self.pa("Dectomax injetável frasco 500 ml"), "Doramectina")
        self.assertEqual(self.pa("INSEMAX POUR ON 5L"), "Cipermetrina + Clorpirifós")
        self.assertEqual(self.pa("ROUNDUP ORIGINAL MAIS 20L"), "Glifosato")
        # "…MAI" está contido em "…MAIS": chave contém o nome, não é semelhança
        self.assertEqual(self.pa("ROUNDUP ORIGINAL MAI 5L"), "Glifosato")

    def test_parecido_vira_so_sugestao(self):
        for nome, sugestao in [
            ("DECTOMAX INJ FRASCO 1000ML", ("Doramectina", "DECTOMAX INJETAVEL FRASCO 500ML")),
            ("ROUNDUP ORIGINAL MAIZ 5L", ("Glifosato", "ROUNDUP ORIGINAL MAIS")),
        ]:
            self.assertEqual(self.pa(nome), "")
            self.assertEqual(self.sug(nome), sugestao)

    def test_sem_sugestao(self):
        for nome in ("ROUNDUP ORIGINAL MAIS 20L", "AMOX JA INJETAVEL FRASCO 100ML", "INJETAVEL FRASCO 100ML"):
            self.assertEqual(self.sug(nome), ("", ""))

    def test_casos_reais(self):
        outros = {n: pa for _, _, n, pa in PARECIDOS}
        sem = NS["_build_pa_lookup"](outros)
        com = NS["_build_pa_lookup"]({**outros, **{n: pa for n, pa, _, _ in PARECIDOS}})
        for nome, certo, _, _ in PARECIDOS:
            self.assertEqual(self.pa(nome, sem), "", nome)
            self.assertEqual(self.pa(nome, com), certo)
        self.assertEqual(self.sug("INSETICIDA PERITO 970 SG 10KG", sem),
                         ("Acetamiprido + Bifentrina", "INSETICIDA SPERTO 10KG"))


if __name__ == "__main__":
    unittest.main()
