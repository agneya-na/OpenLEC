// A block that can be switched off (u_core), with isolation and retention.
// Used with examples/upf/power_gated.upf. Synthesize it without -flatten, so
// that the netlist still has the instance u_core that the UPF names.
module gated_core (
    input            clk,
    input            rst,
    input            save,      // copy the count to always-on shadow registers
    input            restore,   // bring it back after power-up
    input            en,
    output reg [7:0] count,
    output           wrap
);
    reg [7:0] shadow;

    always @(posedge clk)
        if (save) shadow <= count;

    always @(posedge clk)
        if (rst)          count <= 8'd0;
        else if (restore) count <= shadow;
        else if (en)      count <= count + 8'd1;

    assign wrap = &count;
endmodule

module power_gated (
    input        clk,
    input        rst,
    input        iso_en,
    input        save_en,
    input        restore_en,
    input        en,
    output [7:0] count,
    output reg   wrapped
);
    wire [7:0] core_count;
    wire       core_wrap;

    gated_core u_core (
        .clk(clk), .rst(rst), .save(save_en), .restore(restore_en), .en(en),
        .count(core_count), .wrap(core_wrap)
    );

    // Isolation: while iso_en is high, u_core's outputs are held at 0.
    assign count = core_count & {8{~iso_en}};
    wire   wrap  = core_wrap & ~iso_en;

    always @(posedge clk)
        if (rst)       wrapped <= 1'b0;
        else if (wrap) wrapped <= 1'b1;
endmodule
