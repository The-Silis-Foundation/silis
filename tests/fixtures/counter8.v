module counter8 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       en,
    input  wire       load,
    input  wire [7:0] d,
    output reg  [7:0] count,
    output wire       carry_out
);
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            count <= 8'd0;
        end else if (load) begin
            count <= d;
        end else if (en) begin
            count <= count + 8'd1;
        end
    end

    assign carry_out = en & (&count);
endmodule
