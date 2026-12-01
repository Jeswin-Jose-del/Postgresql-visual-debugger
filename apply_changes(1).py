#!/usr/bin/env python3
"""
apply_changes.py - add the [OPT]/[TREE] optimizer logging to a PostgreSQL
source tree.

Run it from the top of the PostgreSQL source folder:
    cd ~/postgres
    python3 apply_changes.py

It finds each spot by searching for text in the code (not by line number), so
it works on slightly different PostgreSQL versions. It is all-or-nothing: if
any spot cannot be found, it prints which one and changes no file.
"""

import os
import re
import sys

OPT = "src/backend/optimizer"
FILES = {
    "planner": OPT + "/plan/planner.c",
    "planmain": OPT + "/plan/planmain.c",
    "allpaths": OPT + "/path/allpaths.c",
    "joinrels": OPT + "/path/joinrels.c",
    "geqo": OPT + "/geqo/geqo_main.c",
    "pathnode": OPT + "/util/pathnode.c",
}

# --------------------------------------------------------------------------
# Code to insert
# --------------------------------------------------------------------------

PATH_TREE_HELPER = r'''/* [OPT] helper: write one path tree to the log as an indented text tree */
static void
opt_log_path_tree(PlannerInfo *root, Path *path, int depth)
{
	const char *name;
	char		tables[256];
	int			len = 0;
	int			rti = -1;

	switch (path->pathtype)
	{
		case T_SeqScan:
			name = "SeqScan";
			break;
		case T_IndexScan:
			name = "IndexScan";
			break;
		case T_IndexOnlyScan:
			name = "IndexOnlyScan";
			break;
		case T_BitmapHeapScan:
			name = "BitmapHeapScan";
			break;
		case T_NestLoop:
			name = "NestLoop";
			break;
		case T_MergeJoin:
			name = "MergeJoin";
			break;
		case T_HashJoin:
			name = "HashJoin";
			break;
		case T_Material:
			name = "Material";
			break;
		case T_Memoize:
			name = "Memoize";
			break;
		case T_Sort:
			name = "Sort";
			break;
		case T_Unique:
			name = "Unique";
			break;
		case T_Agg:
			name = "Aggregate";
			break;
		case T_Gather:
			name = "Gather";
			break;
		case T_GatherMerge:
			name = "GatherMerge";
			break;
		default:
			name = "Other";
			break;
	}

	/* collect the names of the tables this node covers */
	tables[0] = '\0';
	while ((rti = bms_next_member(path->parent->relids, rti)) >= 0)
	{
		RangeTblEntry *rte;

		if (rti >= root->simple_rel_array_size)
			continue;
		rte = root->simple_rte_array[rti];
		if (rte == NULL || rte->rtekind == RTE_JOIN)
			continue;
		len += snprintf(tables + len, sizeof(tables) - len, "%s%s",
						len > 0 ? " " : "", rte->eref->aliasname);
		if (len >= (int) sizeof(tables) - 1)
			break;
	}

	elog(LOG, "[TREE] %*s%s (%s) rows=%.0f cost=%.2f..%.2f",
		 depth * 2, "", name, tables,
		 path->rows, path->startup_cost, path->total_cost);

	/* then print the children, indented one step further */
	if (IsA(path, NestPath) || IsA(path, MergePath) || IsA(path, HashPath))
	{
		JoinPath   *jp = (JoinPath *) path;

		opt_log_path_tree(root, jp->outerjoinpath, depth + 1);
		opt_log_path_tree(root, jp->innerjoinpath, depth + 1);
	}
	else if (IsA(path, MaterialPath))
		opt_log_path_tree(root, ((MaterialPath *) path)->subpath, depth + 1);
	else if (IsA(path, MemoizePath))
		opt_log_path_tree(root, ((MemoizePath *) path)->subpath, depth + 1);
	else if (IsA(path, SortPath))
		opt_log_path_tree(root, ((SortPath *) path)->subpath, depth + 1);
	else if (IsA(path, GatherPath))
		opt_log_path_tree(root, ((GatherPath *) path)->subpath, depth + 1);
	else if (IsA(path, GatherMergePath))
		opt_log_path_tree(root, ((GatherMergePath *) path)->subpath, depth + 1);
}

'''

PLANNER_HELPERS = r'''/* [OPT] snapshot of the join tree, used to detect changes made by rewrites */
static char *opt_tree = NULL;

/* [OPT] helper: write the final plan tree to the log as an indented text tree */
static void
opt_log_plan_tree(PlannerInfo *root, Plan *plan, int depth)
{
	const char *name;
	const char *table = "";

	if (plan == NULL)
		return;

	switch (nodeTag(plan))
	{
		case T_SeqScan:
			name = "SeqScan";
			break;
		case T_IndexScan:
			name = "IndexScan";
			break;
		case T_IndexOnlyScan:
			name = "IndexOnlyScan";
			break;
		case T_BitmapHeapScan:
			name = "BitmapHeapScan";
			break;
		case T_NestLoop:
			name = "NestLoop";
			break;
		case T_MergeJoin:
			name = "MergeJoin";
			break;
		case T_HashJoin:
			name = "HashJoin";
			break;
		case T_Hash:
			name = "Hash";
			break;
		case T_Sort:
			name = "Sort";
			break;
		case T_Material:
			name = "Material";
			break;
		case T_Memoize:
			name = "Memoize";
			break;
		case T_Unique:
			name = "Unique";
			break;
		case T_Gather:
			name = "Gather";
			break;
		case T_GatherMerge:
			name = "GatherMerge";
			break;
		case T_Agg:
			name = "Aggregate";
			break;
		case T_Limit:
			name = "Limit";
			break;
		case T_Result:
			name = "Result";
			break;
		default:
			name = "Other";
			break;
	}

	/* for scans, look up the table name */
	if (IsA(plan, SeqScan) || IsA(plan, IndexScan) ||
		IsA(plan, IndexOnlyScan) || IsA(plan, BitmapHeapScan))
	{
		int			rti = (int) ((Scan *) plan)->scanrelid;

		if (rti > 0 && rti < root->simple_rel_array_size &&
			root->simple_rte_array[rti] != NULL)
			table = root->simple_rte_array[rti]->eref->aliasname;
	}

	elog(LOG, "[TREE] %*s%s%s%s%s rows=%.0f cost=%.2f..%.2f",
		 depth * 2, "", name,
		 table[0] ? " (" : "", table, table[0] ? ")" : "",
		 plan->plan_rows, plan->startup_cost, plan->total_cost);

	opt_log_plan_tree(root, plan->lefttree, depth + 1);
	opt_log_plan_tree(root, plan->righttree, depth + 1);
}

/* [OPT] helper: write the query's join tree to the log as an indented text tree */
static void
opt_log_jointree(PlannerInfo *root, Node *jtnode, int depth)
{
	if (jtnode == NULL)
		return;

	if (IsA(jtnode, RangeTblRef))
	{
		int			varno = ((RangeTblRef *) jtnode)->rtindex;
		RangeTblEntry *rte = (RangeTblEntry *) list_nth(root->parse->rtable, varno - 1);
		const char *kind;

		switch (rte->rtekind)
		{
			case RTE_RELATION:
				kind = "Table";
				break;
			case RTE_SUBQUERY:
				kind = "Subquery";
				break;
			case RTE_RESULT:
				kind = "EmptyResult";
				break;
			default:
				kind = "Other";
				break;
		}
		elog(LOG, "[TREE] %*s%s (%s)", depth * 2, "", kind, rte->eref->aliasname);
	}
	else if (IsA(jtnode, FromExpr))
	{
		FromExpr   *f = (FromExpr *) jtnode;
		ListCell   *l;

		elog(LOG, "[TREE] %*sFromList (%d items, WHERE: %s)", depth * 2, "",
			 list_length(f->fromlist), f->quals ? "yes" : "no");
		foreach(l, f->fromlist)
			opt_log_jointree(root, (Node *) lfirst(l), depth + 1);
	}
	else if (IsA(jtnode, JoinExpr))
	{
		JoinExpr   *j = (JoinExpr *) jtnode;
		const char *jt;

		switch (j->jointype)
		{
			case JOIN_INNER:
				jt = "INNER";
				break;
			case JOIN_LEFT:
				jt = "LEFT";
				break;
			case JOIN_FULL:
				jt = "FULL";
				break;
			case JOIN_RIGHT:
				jt = "RIGHT";
				break;
			case JOIN_SEMI:
				jt = "SEMI";
				break;
			case JOIN_ANTI:
				jt = "ANTI";
				break;
			default:
				jt = "OTHER";
				break;
		}
		elog(LOG, "[TREE] %*sJoin %s", depth * 2, "", jt);
		opt_log_jointree(root, j->larg, depth + 1);
		opt_log_jointree(root, j->rarg, depth + 1);
	}
}

/* [OPT] helper: after a rewrite step, say whether the join tree changed */
static char *
opt_log_rewrite(PlannerInfo *root, const char *step, char *before)
{
	char	   *after = nodeToString(root->parse->jointree);

	if (before == NULL)
	{
		elog(LOG, "[OPT] 2. rewrite: join tree before rewrites");
		opt_log_jointree(root, (Node *) root->parse->jointree, 0);
	}
	else if (strcmp(before, after) != 0)
	{
		elog(LOG, "[OPT] 2. rewrite %s: CHANGED the join tree, now:", step);
		opt_log_jointree(root, (Node *) root->parse->jointree, 0);
	}
	else
		elog(LOG, "[OPT] 2. rewrite %s: no change", step);

	return after;
}

'''

# --------------------------------------------------------------------------
# Editing helpers (all work on a list of lines, without trailing newlines)
# --------------------------------------------------------------------------

class NotFound(Exception):
    pass


def func_start(lines, name):
    """Index of the line 'name(' that starts a function definition."""
    pat = re.compile(r"^" + re.escape(name) + r"\(")
    for i, line in enumerate(lines):
        if pat.match(line):
            # the definition (not a prototype) has '{' on a following line
            for j in range(i + 1, min(i + 15, len(lines))):
                if lines[j] == "{":
                    return i
                if lines[j].rstrip().endswith(";"):
                    break
    raise NotFound("start of function %s()" % name)


def insert_helper_before(lines, func, rettype_line, code):
    """Insert code above the return-type line that sits on top of func(."""
    i = func_start(lines, func)
    if lines[i - 1].strip() != rettype_line:
        raise NotFound("return type '%s' above %s()" % (rettype_line, func))
    lines[i - 1:i - 1] = code.split("\n")


def insert_after_decls(lines, func, stmt):
    """Insert a statement after the variable declarations of func.

    PostgreSQL style puts a blank line after the declarations, so the
    statement goes right after the first blank line in the function body.
    """
    i = func_start(lines, func)
    j = lines.index("{", i)
    for k in range(j + 1, len(lines)):
        if lines[k] == "}":
            break
        if lines[k].strip() == "":
            lines[k + 1:k + 1] = ["\t" + stmt, ""]
            return
    raise NotFound("end of declarations in %s()" % func)


def find_in_func(lines, func, text, start_from=None):
    """Index of the first line containing text, after the start of func."""
    i = func_start(lines, func) if start_from is None else start_from
    for k in range(i, len(lines)):
        if text in lines[k]:
            return k
    raise NotFound("'%s' in %s()" % (text, func))


def insert_after_line(lines, idx, new_lines):
    lines[idx + 1:idx + 1] = new_lines


# --------------------------------------------------------------------------
# The edits, per file
# --------------------------------------------------------------------------

def edit_planner(lines):
    # helpers above standard_planner (which comes before subquery_planner)
    insert_helper_before(lines, "standard_planner", "PlannedStmt *", PLANNER_HELPERS)

    insert_after_decls(lines, "standard_planner",
                       'elog(LOG, "[OPT] 1. standard_planner: entering planner");')
    k = find_in_func(lines, "standard_planner", "top_plan = create_plan(root, best_path);")
    insert_after_line(lines, k, [
        '\telog(LOG, "[OPT] 12. create_plan: final plan built from the cheapest path");',
        "\topt_log_plan_tree(root, top_plan, 0);",
    ])

    insert_after_decls(lines, "subquery_planner",
                       'elog(LOG, "[OPT] 2. subquery_planner: rewrites and subquery handling");')

    start = func_start(lines, "subquery_planner")
    k = find_in_func(lines, "subquery_planner", "replace_empty_jointree(parse);", start)
    insert_after_line(lines, k, ['\topt_tree = opt_log_rewrite(root, "start", NULL);'])
    k = find_in_func(lines, "subquery_planner", "pull_up_sublinks(root);", start)
    insert_after_line(lines, k, ['\topt_tree = opt_log_rewrite(root, "pull_up_sublinks", opt_tree);'])
    k = find_in_func(lines, "subquery_planner", "pull_up_subqueries(root);", start)
    insert_after_line(lines, k, ['\topt_tree = opt_log_rewrite(root, "pull_up_subqueries", opt_tree);'])

    # take a fresh snapshot just before the "if" that guards reduce_outer_joins,
    # so that tidying done in between does not show up as a change
    k = find_in_func(lines, "subquery_planner", "reduce_outer_joins(root);", start)
    insert_after_line(lines, k, ['\topt_tree = opt_log_rewrite(root, "reduce_outer_joins", opt_tree);'])
    g = k
    while g > start and not re.match(r"^\s*if\s*\(", lines[g]):
        g -= 1
    if g == start:
        raise NotFound("'if' line above reduce_outer_joins in subquery_planner()")
    lines[g:g] = ["\topt_tree = nodeToString(root->parse->jointree);"]


def edit_planmain(lines):
    insert_after_decls(lines, "query_planner",
                       'elog(LOG, "[OPT] 3. query_planner: building the join problem");')


def edit_allpaths(lines):
    insert_after_decls(lines, "make_one_rel",
                       'elog(LOG, "[OPT] 4. make_one_rel: starting path generation");')
    insert_after_decls(lines, "make_rel_from_joinlist",
                       'elog(LOG, "[OPT] 5. make_rel_from_joinlist: choosing join search method");')

    insert_helper_before(lines, "standard_join_search", "RelOptInfo *", PATH_TREE_HELPER)
    insert_after_decls(lines, "standard_join_search",
                       'elog(LOG, "[OPT] 6. standard_join_search: bottom-up DP, levels_needed=%d", levels_needed);')
    k = find_in_func(lines, "standard_join_search", "set_cheapest(rel);")
    indent = re.match(r"^(\s*)", lines[k]).group(1)
    insert_after_line(lines, k, [
        "",
        indent + "if (rel->cheapest_total_path != NULL)",
        indent + "{",
        indent + '\telog(LOG, "[TREE] level %d: cheapest path for this set of tables", lev);',
        indent + "\topt_log_path_tree(root, rel->cheapest_total_path, 0);",
        indent + "}",
    ])


def edit_joinrels(lines):
    insert_after_decls(lines, "join_search_one_level",
                       'elog(LOG, "[OPT] 7. join_search_one_level: building joins of size %d", level);')
    insert_after_decls(lines, "make_join_rel",
                       'elog(LOG, "[OPT] 8. make_join_rel: joining a %d-table input with a %d-table input", '
                       'bms_num_members(rel1->relids), bms_num_members(rel2->relids));')


# --------------------------------------------------------------------------
# Extra logs: GEQO switch (9), GEQO settings (9b), level 1 + path counts (10)
# --------------------------------------------------------------------------

LEVEL1_BLOCK = r"""	{
		ListCell   *lc1;

		foreach(lc1, initial_rels)
		{
			RelOptInfo *r1 = (RelOptInfo *) lfirst(lc1);

			if (r1->cheapest_total_path != NULL)
			{
				elog(LOG, "[TREE] level 1: cheapest path for this set of tables (%d paths kept)",
					 list_length(r1->pathlist));
				opt_log_path_tree(root, r1->cheapest_total_path, 0);
			}
		}
	}"""

OLD_LEVEL_LINE = '"[TREE] level %d: cheapest path for this set of tables", lev);'
NEW_LEVEL_LINE = ('"[TREE] level %d: cheapest path for this set of tables (%d paths kept)", '
                  'lev, list_length(rel->pathlist));')


def edit_allpaths_extra(lines):
    # 9: just before the if/else that picks GEQO or standard DP
    k = find_in_func(lines, "make_rel_from_joinlist", "if (join_search_hook)")
    indent = re.match(r"^(\s*)", lines[k]).group(1)
    lines[k:k] = [
        indent + 'elog(LOG, "[OPT] 9. join search method: %d tables, geqo_threshold=%d, enable_geqo=%s -> %s",',
        indent + '\t levels_needed, geqo_threshold, enable_geqo ? "on" : "off",',
        indent + '\t (enable_geqo && levels_needed >= geqo_threshold) ? "GEQO (genetic)" : "standard DP");',
        "",
    ]
    # 10: level 1 trees, right after join_rel_level[1] is filled
    k = find_in_func(lines, "standard_join_search", "root->join_rel_level[1] = initial_rels;")
    lines[k + 1:k + 1] = [""] + LEVEL1_BLOCK.split("\n")
    # path count on the existing level-N line
    for i, line in enumerate(lines):
        if OLD_LEVEL_LINE in line:
            lines[i] = line.replace(OLD_LEVEL_LINE, NEW_LEVEL_LINE)
            return
    raise NotFound("the '[TREE] level %d' line in standard_join_search()")


def edit_geqo(lines):
    k = find_in_func(lines, "geqo", "number_generations = gimme_number_generations(pool_size);")
    lines[k + 1:k + 1] = [
        '\telog(LOG, "[OPT] 9b. geqo: genetic search over %d tables, pool_size=%d, generations=%d",',
        "\t\t number_of_rels, pool_size, number_generations);",
    ]


# --------------------------------------------------------------------------
# System-R DP logs ([DP] lines): table numbers, pairs tried, plans offered
# --------------------------------------------------------------------------

RELIDS_HELPER = r"""/* [DP] helper: write a set of table numbers as "1 2 5" */
static char *
opt_relids_str(Relids relids, char *buf, int size)
{
	int			len = 0;
	int			x = -1;

	buf[0] = '\0';
	while ((x = bms_next_member(relids, x)) >= 0 && len < size - 12)
		len += snprintf(buf + len, size - len, "%s%d", len > 0 ? " " : "", x);
	return buf;
}
"""

PATHNAME_HELPER = r"""/* [DP] helper: short name of a path's operator */
static const char *
opt_path_name(Path *path)
{
	switch (path->pathtype)
	{
		case T_SeqScan:
			return "SeqScan";
		case T_IndexScan:
			return "IndexScan";
		case T_IndexOnlyScan:
			return "IndexOnlyScan";
		case T_BitmapHeapScan:
			return "BitmapHeapScan";
		case T_NestLoop:
			return "NestLoop";
		case T_MergeJoin:
			return "MergeJoin";
		case T_HashJoin:
			return "HashJoin";
		case T_Material:
			return "Material";
		case T_Memoize:
			return "Memoize";
		case T_Sort:
			return "Sort";
		case T_Unique:
			return "Unique";
		case T_Agg:
			return "Aggregate";
		case T_Gather:
			return "Gather";
		case T_GatherMerge:
			return "GatherMerge";
		case T_Result:
			return "Result";
		default:
			return "Other";
	}
}
"""

TABLE_MAP_BLOCK = r"""	{
		int			opt_rti;

		for (opt_rti = 1; opt_rti < root->simple_rel_array_size; opt_rti++)
		{
			RangeTblEntry *opt_rte = root->simple_rte_array[opt_rti];

			if (opt_rte != NULL && opt_rte->rtekind == RTE_RELATION &&
				root->simple_rel_array[opt_rti] != NULL)
				elog(LOG, "[DP] table %d = %s", opt_rti, opt_rte->eref->aliasname);
		}
	}"""

TRY_BLOCK = r"""	{
		char		opt_b1[128];
		char		opt_b2[128];

		elog(LOG, "[DP] try {%s} x {%s}",
			 opt_relids_str(rel1->relids, opt_b1, sizeof(opt_b1)),
			 opt_relids_str(rel2->relids, opt_b2, sizeof(opt_b2)));
	}"""

ADD_BLOCK = r"""	{
		char		opt_b1[128];
		char		opt_b2[128];
		char		opt_b3[128];
		bool		opt_is_join = IsA(new_path, NestPath) ||
			IsA(new_path, MergePath) || IsA(new_path, HashPath);

		opt_b2[0] = '\0';
		opt_b3[0] = '\0';
		if (opt_is_join)
		{
			opt_relids_str(((JoinPath *) new_path)->outerjoinpath->parent->relids,
						   opt_b2, sizeof(opt_b2));
			opt_relids_str(((JoinPath *) new_path)->innerjoinpath->parent->relids,
						   opt_b3, sizeof(opt_b3));
		}
		elog(LOG, "[DP] add rel={%s} type=%s outer={%s} inner={%s} rows=%.0f cost=%.2f..%.2f sorted=%s param=%s -> %s removed=%d",
			 opt_relids_str(parent_rel->relids, opt_b1, sizeof(opt_b1)),
			 opt_path_name(new_path), opt_b2, opt_b3,
			 new_path->rows, new_path->startup_cost, new_path->total_cost,
			 new_path_pathkeys != NIL ? "yes" : "no",
			 new_path->param_info != NULL ? "yes" : "no",
			 accept_new ? "kept" : "rejected",
			 opt_pathlist_before - list_length(parent_rel->pathlist));
	}
"""


def edit_allpaths_dp(lines):
    # which number is which table, logged once per join problem
    k = find_in_func(lines, "make_one_rel", "[OPT] 4. make_one_rel")
    lines[k + 1:k + 1] = [""] + TABLE_MAP_BLOCK.split("\n")


def edit_joinrels_dp(lines):
    insert_helper_before(lines, "join_search_one_level", "void", RELIDS_HELPER)
    k = find_in_func(lines, "make_join_rel", "[OPT] 8. make_join_rel")
    lines[k + 1:k + 1] = TRY_BLOCK.split("\n")


def edit_pathnode_dp(lines):
    insert_helper_before(lines, "add_path", "void", RELIDS_HELPER + "\n" + PATHNAME_HELPER)
    start = func_start(lines, "add_path")
    # a counter declared with the other variables
    for k in range(start, len(lines)):
        if re.match(r"^\tListCell\s+\*p1;", lines[k]):
            lines[k + 1:k + 1] = ["\tint\t\t\topt_pathlist_before;"]
            break
    else:
        raise NotFound("'ListCell *p1;' in add_path()")
    # remember how many paths there were before the comparison loop
    k = find_in_func(lines, "add_path", "new_path_pathkeys = new_path->param_info ? NIL : new_path->pathkeys;")
    lines[k + 1:k + 1] = ["\topt_pathlist_before = list_length(parent_rel->pathlist);"]
    # after the loop, before the new path is inserted or freed: log the verdict
    for k in range(func_start(lines, "add_path"), len(lines)):
        if re.match(r"^\tif \(accept_new\)\s*$", lines[k]):
            lines[k:k] = ADD_BLOCK.split("\n")
            return
        if lines[k] == "}":
            break
    raise NotFound("'if (accept_new)' at the end of add_path()")


# (file key, marker that means "already done", edit function)
EDITS = [
    ("planner", "[OPT] 1.", edit_planner),
    ("planmain", "[OPT] 3.", edit_planmain),
    ("allpaths", "[OPT] 4.", edit_allpaths),
    ("allpaths", "[OPT] 9.", edit_allpaths_extra),
    ("joinrels", "[OPT] 7.", edit_joinrels),
    ("geqo", "[OPT] 9b.", edit_geqo),
    ("allpaths", "[DP] table", edit_allpaths_dp),
    ("joinrels", "[DP] try", edit_joinrels_dp),
    ("pathnode", "[DP] add", edit_pathnode_dp),
]


def main():
    missing = [p for p in FILES.values() if not os.path.isfile(p)]
    if missing:
        sys.exit("Run this from the top of the PostgreSQL source folder (cd ~/postgres).\n"
                 "Not found: " + ", ".join(missing))

    texts = {}
    for path in FILES.values():
        with open(path, newline="") as f:
            texts[path] = f.read()
        if "\r\n" in texts[path]:
            sys.exit("%s has Windows (CRLF) line endings. Clone the source inside the "
                     "Linux home folder (~), not under /mnt/c." % path)

    changed = set()
    for key, marker, func in EDITS:
        path = FILES[key]
        if marker in texts[path]:
            print("already done:", func.__name__, "in", path)
            continue
        lines = texts[path].split("\n")
        try:
            func(lines)
        except NotFound as e:
            sys.exit("Could not find %s in %s.\nNo file was changed." % (e, path))
        texts[path] = "\n".join(lines)
        changed.add(path)

    for path in sorted(changed):
        with open(path, "w", newline="") as f:
            f.write(texts[path])
        print("updated", path)
    if changed:
        print("Done. Now rebuild: make -j4 && make install, then restart the server.")
    else:
        print("Nothing to do: all changes are already in place.")


if __name__ == "__main__":
    main()
