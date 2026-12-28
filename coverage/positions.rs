// Test builds use the matching compiler's parser, including its byte offsets.
// No compiler files are changed. This helper emits offsets, never source text.
mod ast;
mod lexer;
mod parse;
use ast::{Expr, Stmt, E, S};

fn expression(expr: &Expr, out: &mut Vec<usize>) {
    match &expr.1 {
        E::Array(items) => items.iter().for_each(|item| expression(item, out)),
        E::Closure(callback) => block(&callback.body, out),
        E::Unary(_, value) | E::Index(_, value) => expression(value, out),
        E::Call(_, args) => args.iter().for_each(|(_, arg)| expression(arg, out)),
        E::Binary(_, a, b) => {
            expression(a, out);
            expression(b, out);
        }
        E::Num(_)
        | E::Float(_)
        | E::Str(_)
        | E::Bool(_)
        | E::Var(_)
        | E::Field(_, _)
        | E::Len(_) => {}
    }
}

fn block(body: &[Stmt], out: &mut Vec<usize>) {
    for Stmt(pos, statement) in body {
        out.push(*pos);
        match statement {
            S::If(test, yes, no) => {
                expression(test, out);
                block(yes, out);
                block(no, out);
            }
            S::While(test, body) => {
                expression(test, out);
                block(body, out);
            }
            S::Range(_, from, to, body) => {
                expression(from, out);
                expression(to, out);
                block(body, out);
            }
            S::Each(_, _, _, body) => block(body, out),
            S::SetIndex(_, key, value) => {
                expression(key, out);
                expression(value, out);
            }
            S::Assign(_, value)
            | S::SetField(_, _, value)
            | S::Eval(value)
            | S::Return(Some(value)) => expression(value, out),
            S::Move(_, _) | S::Return(None) | S::ReturnMove(_) => {}
        }
    }
}

fn main() -> Result<(), String> {
    for (file, path) in std::env::args().skip(1).enumerate() {
        let src = std::fs::read_to_string(&path).map_err(|e| e.to_string())?;
        let unit = parse::unit(&src, 0).map_err(|e| format!("{path}: {}", e.message))?;
        let mut offsets = Vec::new();
        for function in unit.funcs {
            block(&function.body, &mut offsets);
        }
        let tokens = lexer::lex(&src).map_err(|e| e.message)?;
        for pos in offsets {
            let at = tokens
                .binary_search_by_key(&pos, |t| t.pos)
                .map_err(|_| "missing statement")?;
            let key = tokens[at].text;
            if matches!(key, "if" | "while") {
                // A closure in the predicate can have its own block.
                let mut depth = 0;
                let end = tokens[at + 1..]
                    .iter()
                    .find(|t| {
                        match t.text {
                            "{" if depth == 0 => return true,
                            "(" | "[" | "{" => depth += 1,
                            ")" | "]" | "}" => depth -= 1,
                            _ => {}
                        }
                        false
                    })
                    .ok_or("missing conditional block")?;
                println!("{file} {pos} {key} {}", end.pos);
            } else {
                println!("{file} {pos} stmt 0");
            }
        }
    }
    Ok(())
}
